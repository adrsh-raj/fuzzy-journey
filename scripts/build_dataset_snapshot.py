#!/usr/bin/env python3
"""Offline CLI generating a deterministic hash-addressable dataset snapshot manifest.

Validates all supplied evidence before writing any output artifact:
- Watchlist YAML (optionally cross-checked uniquely against BOD instrument master).
- Strict zero-silent-skip manifest & raw-artifact audit (``strict`` by default;
  ``allow-unsigned-legacy`` explicitly labels and blocks unsigned manifests).
- Multi-year ``CompositeCalendarResolver`` with deterministic supersession and gap
  detection (never assumes an ordinary weekday is a trading day).
- Optional validated lifecycle registry bound 1-to-1 to every cohort key.
- Optional validated corporate-action register and coverage metadata.
- Read-only inspection of canonical SQLite and backfill state SQLite databases.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from fuzzy_journey.data.canonical.normalizer import RawArtifactVerificationError
from fuzzy_journey.data.canonical.snapshot import (
    MANIFEST_POLICY_ALLOW_UNSIGNED,
    MANIFEST_POLICY_STRICT,
    MANIFEST_SCOPE_ALL,
    MANIFEST_SCOPE_BACKFILL_REFERENCED,
    ManifestAuditError,
    audit_manifest_directory,
    build_dataset_snapshot,
    write_dataset_snapshot,
)
from fuzzy_journey.data.corporate_actions import (
    AdjustmentPolicyError,
    CorporateActionRegister,
    load_corporate_action_register,
    resolve_price_basis,
)
from fuzzy_journey.data.ingestion import BackfillChunkRecord, BackfillStateStore
from fuzzy_journey.data.instruments import (
    LifecycleEvidenceError,
    WatchlistError,
    bind_lifecycles_to_cohort,
    load_lifecycle_registry,
    load_watchlist,
    parse_instrument_master,
    resolve_watchlist,
)
from fuzzy_journey.data.models import InstrumentLifecycle, InstrumentRecord
from fuzzy_journey.data.storage import SQLiteCanonicalStore
from fuzzy_journey.data.validation import (
    CalendarError,
    CompletenessReport,
    CompositeCalendarResolver,
    TradingCalendarSnapshot,
    evaluate_completeness,
    load_calendar_snapshot,
)


def _parse_date(raw: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid YYYY-MM-DD date: {raw}") from exc


def _load_and_verify_bod_master(
    bod_path: Path | None,
    *,
    expected_sha256: str | None,
) -> tuple[tuple[InstrumentRecord, ...] | None, str | None]:
    if bod_path is None:
        if expected_sha256 is not None:
            raise ValueError("--expected-bod-sha256 requires --instrument-master-raw.")
        return None, None
    if not bod_path.is_file():
        raise ValueError(f"BOD instrument master file not found: {bod_path}")
    raw_bytes = bod_path.read_bytes()
    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    if expected_sha256 is not None:
        expected_clean = expected_sha256.strip().lower()
        if len(expected_clean) != 64 or any(c not in "0123456789abcdef" for c in expected_clean):
            raise ValueError("--expected-bod-sha256 must be a 64-character hex digest.")
        if not hmac.compare_digest(actual_sha, expected_clean):
            raise ValueError(
                f"BOD instrument master SHA-256 mismatch: expected {expected_clean}, "
                f"got {actual_sha}."
            )
    records, _ = parse_instrument_master(
        raw_bytes,
        source_url="local_verified_bod_snapshot",
        downloaded_at="1970-01-01T00:00:00+00:00",
    )
    return records, actual_sha


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build a deterministic Phase 3.5 dataset snapshot manifest."
    )
    parser.add_argument("--data-dir", type=Path, required=True, help="Root local data directory")
    parser.add_argument("--db-path", type=Path, required=True, help="Canonical SQLite DB path")
    parser.add_argument("--state-db", type=Path, default=None, help="Backfill state SQLite path")
    parser.add_argument("--watchlist", type=Path, required=True, help="Watchlist YAML path")
    parser.add_argument("--from-date", type=_parse_date, required=True, help="Start YYYY-MM-DD")
    parser.add_argument("--to-date", type=_parse_date, required=True, help="End YYYY-MM-DD")
    parser.add_argument(
        "--calendar-snapshot",
        type=Path,
        action="append",
        default=[],
        help="Versioned TradingCalendarSnapshot JSON path (repeatable for multi-year)",
    )
    parser.add_argument(
        "--lifecycle-json",
        type=Path,
        action="append",
        default=[],
        help="Validated InstrumentLifecycle single-record or registry JSON (repeatable)",
    )
    parser.add_argument(
        "--corporate-action-register",
        type=Path,
        default=None,
        help="Validated corporate-action register JSON path",
    )
    parser.add_argument(
        "--instrument-master-raw",
        type=Path,
        default=None,
        help="Optional BOD NSE.json.gz/JSON master for unique watchlist & manifest cross-check",
    )
    parser.add_argument(
        "--expected-bod-sha256",
        default=None,
        help="Optional expected SHA-256 hex digest for --instrument-master-raw",
    )
    parser.add_argument(
        "--manifest-trust-policy",
        choices=(MANIFEST_POLICY_STRICT, MANIFEST_POLICY_ALLOW_UNSIGNED),
        default=MANIFEST_POLICY_STRICT,
        help="Manifest integrity policy (default: strict; never silently skips errors)",
    )
    parser.add_argument(
        "--manifest-scope",
        choices=(MANIFEST_SCOPE_ALL, MANIFEST_SCOPE_BACKFILL_REFERENCED),
        default=MANIFEST_SCOPE_ALL,
        help="Scan all historical manifests or strictly audit backfill-referenced ones",
    )
    parser.add_argument(
        "--provider-price-basis-status",
        default="UNCONFIRMED",
        help="Empirical provider price-basis status (default: UNCONFIRMED)",
    )
    parser.add_argument(
        "--tick-size-unit-status",
        default="unconfirmed",
        help="Tick-size unit verification status (default: unconfirmed)",
    )
    parser.add_argument(
        "--tick-size-evidence-ref",
        default=None,
        help="Optional evidence reference describing tick-size unit status",
    )
    parser.add_argument("--source-commit-sha", default=None, help="Exact Git commit SHA")
    parser.add_argument("--output-json", type=Path, default=None, help="Optional snapshot JSON out")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.to_date < args.from_date:
            raise ValueError("to_date cannot precede from_date.")
        if not args.db_path.is_file():
            raise ValueError(f"Canonical SQLite DB not found: {args.db_path}")
        if args.state_db is not None and not args.state_db.is_file():
            raise ValueError(f"Backfill state SQLite DB not found: {args.state_db}")
        if args.manifest_scope == MANIFEST_SCOPE_BACKFILL_REFERENCED and args.state_db is None:
            raise ValueError("--manifest-scope backfill-referenced requires --state-db.")

        resolve_price_basis(args.provider_price_basis_status)
        symbols = load_watchlist(args.watchlist)
        instruments, bod_sha256 = _load_and_verify_bod_master(
            args.instrument_master_raw,
            expected_sha256=args.expected_bod_sha256,
        )

        raw_calendars: list[TradingCalendarSnapshot] = [
            load_calendar_snapshot(p) for p in args.calendar_snapshot
        ]
        composite_calendar: CompositeCalendarResolver | None = (
            CompositeCalendarResolver(raw_calendars) if raw_calendars else None
        )

        ca_register: CorporateActionRegister | None = (
            load_corporate_action_register(args.corporate_action_register)
            if args.corporate_action_register is not None
            else None
        )

        chunks: tuple[BackfillChunkRecord, ...] = ()
        referenced_manifest_paths: list[str] | None = None
        if args.state_db is not None:
            with BackfillStateStore(args.state_db) as state_store:
                chunks = state_store.fetch_chunks(interval="5m")
            referenced_manifest_paths = [
                ch.last_manifest_file_path
                for ch in chunks
                if ch.last_manifest_file_path is not None
            ]

        audit = audit_manifest_directory(
            data_dir=args.data_dir,
            trust_policy=args.manifest_trust_policy,
            scope=args.manifest_scope,
            referenced_manifest_paths=referenced_manifest_paths,
            instruments=instruments,
            expected_bod_master_sha256=args.expected_bod_sha256,
            bod_master_raw_path=args.instrument_master_raw,
        )

        symbol_to_key: dict[str, str] = {}
        if instruments is not None:
            resolved, unresolved = resolve_watchlist(symbols, instruments)
            if unresolved:
                details = "; ".join(f"{sym}: {err}" for sym, err in sorted(unresolved.items()))
                raise ValueError(f"Watchlist BOD resolution failed: {details}")
            for sym, rec in resolved.items():
                symbol_to_key[sym] = rec.instrument_key
        else:
            for ref in audit.accepted:
                if ref.trading_symbol:
                    existing = symbol_to_key.get(ref.trading_symbol)
                    if existing is not None and existing != ref.instrument_key:
                        raise ValueError(
                            f"Ambiguous manifest mapping for symbol {ref.trading_symbol!r}: "
                            f"{existing} vs {ref.instrument_key}."
                        )
                    symbol_to_key[ref.trading_symbol] = ref.instrument_key

        with SQLiteCanonicalStore(args.db_path) as store:
            candles = store.fetch_canonical_candles()
            observations = store.fetch_canonical_observations()
            revisions = store.fetch_observation_revisions()
            quarantine = store.fetch_quarantine_records()

        for c in candles:
            if c.trading_symbol and c.trading_symbol not in symbol_to_key:
                symbol_to_key[c.trading_symbol] = c.instrument_key

        cohort: list[dict[str, str]] = []
        cohort_keys: list[str] = []
        for sym in symbols:
            if sym not in symbol_to_key:
                raise ValueError(f"Unable to resolve configured watchlist symbol {sym!r}.")
            key = symbol_to_key[sym]
            isin = key.split("|", 1)[1] if "|" in key else ""
            cohort.append({"instrument_key": key, "isin": isin, "trading_symbol": sym})
            cohort_keys.append(key)

        lifecycles: tuple[InstrumentLifecycle, ...] = ()
        lifecycle_by_key: dict[str, InstrumentLifecycle] = {}
        if args.lifecycle_json:
            lifecycles = load_lifecycle_registry(args.lifecycle_json)
            lifecycle_by_key = bind_lifecycles_to_cohort(lifecycles, cohort_keys)

        reports: list[CompletenessReport] = []
        for item in cohort:
            key = item["instrument_key"]
            sym = item["trading_symbol"]
            isin = item["isin"]
            reports.append(
                evaluate_completeness(
                    instrument_key=key,
                    interval="5m",
                    from_date=args.from_date,
                    to_date=args.to_date,
                    candles=[c for c in candles if c.instrument_key == key],
                    calendar_snapshot=composite_calendar,
                    lifecycle=lifecycle_by_key.get(key),
                    quarantine_records=[q for q in quarantine if q.instrument_key == key],
                    chunks=[ch for ch in chunks if ch.instrument_key == key],
                    trading_symbol=sym,
                    isin=isin,
                )
            )

        raw_shas = sorted(set(audit.raw_sha256s) | {c.source_raw_sha256 for c in candles})
        manifest_shas = list(audit.manifest_semantic_sha256s)
        bod_label = args.instrument_master_raw.name if args.instrument_master_raw else None

        snapshot = build_dataset_snapshot(
            provider="upstox",
            endpoint_identifier=(
                "/v3/historical-candle/{instrument_key}/minutes/{interval}/{to_date}/{from_date}"
            ),
            interval="5m",
            requested_from_date=args.from_date.isoformat(),
            requested_to_date=args.to_date.isoformat(),
            cohort=cohort,
            raw_artifact_sha256s=raw_shas,
            manifest_semantic_sha256s=manifest_shas,
            candles=candles,
            observations=observations,
            revisions=revisions,
            corporate_action_register=ca_register,
            provider_price_basis_status=args.provider_price_basis_status,
            calendar_snapshots=raw_calendars,
            composite_calendar=composite_calendar,
            lifecycles=lifecycles,
            tick_size_unit_status=args.tick_size_unit_status,
            tick_size_evidence_ref=args.tick_size_evidence_ref,
            source_commit_sha=args.source_commit_sha,
            backfill_chunks=chunks,
            completeness_reports=reports,
            integrity_status=audit.integrity_status,
            manifest_inventory=audit.to_inventory_dict(),
            bod_master_sha256=bod_sha256,
            bod_master_path=bod_label,
        )
        if args.output_json is not None:
            saved = write_dataset_snapshot(snapshot, args.output_json)
            print(f"Snapshot written: {saved}", file=sys.stderr)
        print(json.dumps(snapshot.to_dict(), indent=2, sort_keys=True))
        return 0 if snapshot.payload["final_gate_status"] == "PASS" else 1
    except ManifestAuditError as exc:
        print(
            json.dumps(
                {
                    "error": str(exc),
                    "manifest_inventory": exc.audit_result.to_inventory_dict(),
                },
                indent=2,
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 2
    except (
        AdjustmentPolicyError,
        CalendarError,
        LifecycleEvidenceError,
        RawArtifactVerificationError,
        WatchlistError,
        ValueError,
        OSError,
    ) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
