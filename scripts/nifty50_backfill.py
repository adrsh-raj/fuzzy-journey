#!/usr/bin/env python3
"""Resumable point-in-time historical 5-minute backfill & v2 canonical builder for NIFTY 50.

Key safety guarantees:
- Reuses verified existing chunks from ``backfill_state.sqlite3`` read-only
  (verifying raw file + manifest SHA-256 sidecar before marking reused).
- Never mutates existing 10-symbol raw files, old DBs, or snapshots v1/v2/v3.
- Fetches ``NSE_INDEX|Nifty 50`` (2022-01-01..to_date) plus every available equity
  constituent over its evidenced membership intervals (plus optional warm-up days).
- Writes into new versioned journal ``nifty50_backfill_state.sqlite3`` and canonical
  store ``nifty50_canonical_v1.sqlite3`` (schema 2.0).
- Conservative rolling rate limiter (8/s, 250/min, 1400/30 min) under Upstox caps.
- Checkpoints after every bounded batch to ``<data_dir>/reports/nifty50_backfill_checkpoint.json``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

from fuzzy_journey.config import ConfigurationError, load_config
from fuzzy_journey.data.canonical.nifty50_normalizer import normalize_raw_v2
from fuzzy_journey.data.ingestion.backfill import (
    BackfillChunk,
    BackfillStateStore,
    ChunkStatus,
    RollingRateLimiter,
    plan_backfill_chunks,
)
from fuzzy_journey.data.ingestion.pipeline import (
    _content_addressed_path,
    save_raw_bytes,
    write_manifest_artifact,
)
from fuzzy_journey.data.providers import (
    AuthenticationError,
    PermissionDeniedError,
    ProviderContractError,
    RateLimitError,
    TransientProviderError,
    UpstoxProvider,
)
from fuzzy_journey.data.providers.upstox import (
    UPSTOX_API_VERSION,
    UPSTOX_HISTORICAL_ENDPOINT_TEMPLATE,
    UPSTOX_MIN_MINUTE_HISTORY_DATE,
    UPSTOX_PROVIDER_NAME,
)
from fuzzy_journey.data.storage.nifty50_store import (
    INSTRUMENT_KIND_EQUITY,
    INSTRUMENT_KIND_INDEX,
    Nifty50CanonicalStore,
)
from fuzzy_journey.data.universes import Nifty50Registry, load_nifty50_registry
from fuzzy_journey.data.validation.calendar import (
    CompositeCalendarResolver,
    load_calendar_snapshot,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REGISTRY_PATH = REPO_ROOT / "configs" / "universes" / "nifty50_membership_2022_2027.json"
DEFAULT_CALENDAR_PATHS: tuple[Path, ...] = (
    REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2022_v1_partial.json",
    REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2023_v2_partial.json",
    REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2024_v2_partial.json",
    REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2025_v1_partial.json",
    REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2026_v2.json",
    REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2027_v1_partial.json",
)


def _safe_slug(val: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in val.strip()).strip("_")


def _parse_date(raw: str) -> date:
    return date.fromisoformat(raw)


def _git_head_sha() -> str | None:
    import shutil

    git_bin = shutil.which("git")
    if git_bin is None:
        return None
    try:
        return (
            subprocess.check_output(  # noqa: S603 - fixed read-only git rev-parse
                [git_bin, "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()
            or None
        )
    except (OSError, subprocess.SubprocessError):
        return None


@dataclass(frozen=True)
class PlannedUnit:
    instrument_kind: str
    instrument_key: str
    trading_symbol: str
    from_date: date
    to_date: date
    source_mode: str  # "REUSE_LEGACY" | "ALREADY_DONE" | "FETCH" | "UNAVAILABLE"
    legacy_raw_rel: str | None = None
    legacy_manifest_rel: str | None = None
    legacy_raw_sha256: str | None = None


def _load_legacy_verified_chunks(
    legacy_state_db: Path, *, data_dir: Path
) -> dict[tuple[str, str, str], tuple[str, str, str]]:
    """Read-only lookup of verified existing starter chunks (checks raw SHA + manifest sidecar)."""
    if not legacy_state_db.is_file():
        return {}
    uri = f"file:{quote(str(legacy_state_db.resolve()))}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    verified: dict[tuple[str, str, str], tuple[str, str, str]] = {}
    try:
        rows = conn.execute(
            """
            SELECT instrument_key, from_date, to_date, status,
                   last_raw_sha256, last_raw_file_path, last_manifest_file_path
            FROM backfill_chunks
            WHERE provider='upstox' AND interval='5m'
              AND status IN ('SUCCEEDED', 'SUCCEEDED_NO_DATA')
            """
        ).fetchall()
        for r in rows:
            raw_rel = str(r["last_raw_file_path"] or "")
            man_rel = str(r["last_manifest_file_path"] or "")
            expected_sha = str(r["last_raw_sha256"] or "").lower()
            raw_p = data_dir / raw_rel
            man_p = data_dir / man_rel
            sidecar_p = man_p.with_suffix(man_p.suffix + ".sha256")
            if not (raw_p.is_file() and man_p.is_file() and sidecar_p.is_file()):
                continue
            actual_raw_sha = hashlib.sha256(raw_p.read_bytes()).hexdigest()
            if actual_raw_sha != expected_sha:
                continue
            actual_man_sha = hashlib.sha256(man_p.read_bytes()).hexdigest()
            expected_man_sha = sidecar_p.read_text(encoding="ascii").strip().lower()
            if actual_man_sha != expected_man_sha:
                continue
            key = (str(r["instrument_key"]), str(r["from_date"]), str(r["to_date"]))
            verified[key] = (raw_rel, man_rel, expected_sha)
    finally:
        conn.close()
    return verified


def build_plan(
    *,
    registry: Nifty50Registry,
    from_date: date,
    to_date: date,
    data_dir: Path,
    legacy_state_db: Path,
    state_store: BackfillStateStore | None,
    warmup_days: int = 0,
    include_full_starter_history: bool = True,
) -> tuple[list[PlannedUnit], dict[str, object]]:
    legacy_map = _load_legacy_verified_chunks(legacy_state_db, data_dir=data_dir)
    starter_keys = sorted({k[0] for k in legacy_map})
    units: list[PlannedUnit] = []
    unavailable_syms: list[str] = []

    # 1. Index full range
    idx_key = registry.index_definition.instrument_key
    idx_sym = registry.index_definition.trading_symbol
    for ch in plan_backfill_chunks(from_date, to_date):
        existing = (
            state_store.get_chunk(
                provider=UPSTOX_PROVIDER_NAME,
                instrument_key=idx_key,
                interval="5m",
                chunk=ch,
            )
            if state_store is not None
            else None
        )
        mode = (
            "ALREADY_DONE"
            if existing is not None
            and existing.status
            in {ChunkStatus.SUCCEEDED.value, ChunkStatus.SUCCEEDED_NO_DATA.value}
            else "FETCH"
        )
        units.append(
            PlannedUnit(
                instrument_kind=INSTRUMENT_KIND_INDEX,
                instrument_key=idx_key,
                trading_symbol=idx_sym,
                from_date=ch.from_date,
                to_date=ch.to_date,
                source_mode=mode,
            )
        )

    # 2. Group equity fetch windows by unique security (membership intervals + optional warmup).
    by_sec: dict[str, tuple[str, str | None, str, list[tuple[date, date]]]] = {}
    for period, ov_s, ov_e in registry.membership_intervals_for_range(from_date, to_date):
        if period.provider_availability != "AVAILABLE_IN_BOD" or period.instrument_key is None:
            unavailable_syms.append(f"{period.trading_symbol}({period.security_id})")
            units.append(
                PlannedUnit(
                    instrument_kind=INSTRUMENT_KIND_EQUITY,
                    instrument_key=period.security_id,
                    trading_symbol=period.trading_symbol,
                    from_date=ov_s,
                    to_date=ov_e,
                    source_mode="UNAVAILABLE",
                )
            )
            continue
        eff_start = ov_s
        if period.trading_listed_from is not None and period.trading_listed_from > eff_start:
            eff_start = period.trading_listed_from
        if warmup_days > 0:
            eff_start = max(UPSTOX_MIN_MINUTE_HISTORY_DATE, eff_start - timedelta(days=warmup_days))
        if period.trading_listed_from is not None and eff_start < period.trading_listed_from:
            eff_start = period.trading_listed_from
        if eff_start > ov_e:
            continue
        rec = by_sec.setdefault(
            period.instrument_key,
            (period.trading_symbol, period.isin, period.provider_availability, []),
        )
        rec[3].append((eff_start, ov_e))

    # Optionally include full 2022-01-01..to_date for starter 10 stocks so ALL 610 chunks are reused
    # (out-of-index bars stay clearly separated via index_membership table!).
    if include_full_starter_history:
        for sk in starter_keys:
            if sk in by_sec:
                by_sec[sk][3].append((from_date, to_date))

    for inst_key in sorted(by_sec):
        sym, _, _, raw_spans = by_sec[inst_key]
        # Merge overlapping spans and expand into monthly calendar chunks.
        raw_spans.sort()
        merged: list[tuple[date, date]] = []
        for s, e in raw_spans:
            if not merged or s > merged[-1][1] + timedelta(days=1):
                merged.append((s, e))
            else:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))

        # Prefer reusing exact existing legacy month chunks verbatim where aligned!
        seen_chunks: set[tuple[date, date]] = set()
        for s, e in merged:
            for ch in plan_backfill_chunks(s, e):
                if (ch.from_date, ch.to_date) in seen_chunks:
                    continue
                seen_chunks.add((ch.from_date, ch.to_date))
                lkey = (inst_key, ch.from_date.isoformat(), ch.to_date.isoformat())
                existing = (
                    state_store.get_chunk(
                        provider=UPSTOX_PROVIDER_NAME,
                        instrument_key=inst_key,
                        interval="5m",
                        chunk=ch,
                    )
                    if state_store is not None
                    else None
                )
                if existing is not None and existing.status in {
                    ChunkStatus.SUCCEEDED.value,
                    ChunkStatus.SUCCEEDED_NO_DATA.value,
                }:
                    units.append(
                        PlannedUnit(
                            instrument_kind=INSTRUMENT_KIND_EQUITY,
                            instrument_key=inst_key,
                            trading_symbol=sym,
                            from_date=ch.from_date,
                            to_date=ch.to_date,
                            source_mode="ALREADY_DONE",
                            legacy_raw_rel=existing.last_raw_file_path,
                            legacy_manifest_rel=existing.last_manifest_file_path,
                            legacy_raw_sha256=existing.last_raw_sha256,
                        )
                    )
                elif lkey in legacy_map:
                    raw_rel, man_rel, rsha = legacy_map[lkey]
                    units.append(
                        PlannedUnit(
                            instrument_kind=INSTRUMENT_KIND_EQUITY,
                            instrument_key=inst_key,
                            trading_symbol=sym,
                            from_date=ch.from_date,
                            to_date=ch.to_date,
                            source_mode="REUSE_LEGACY",
                            legacy_raw_rel=raw_rel,
                            legacy_manifest_rel=man_rel,
                            legacy_raw_sha256=rsha,
                        )
                    )
                else:
                    units.append(
                        PlannedUnit(
                            instrument_kind=INSTRUMENT_KIND_EQUITY,
                            instrument_key=inst_key,
                            trading_symbol=sym,
                            from_date=ch.from_date,
                            to_date=ch.to_date,
                            source_mode="FETCH",
                        )
                    )

    counts = {
        "unique_securities_in_registry": len(registry.all_unique_securities()),
        "membership_periods": len(registry.membership_periods),
        "total_planned_units": len(units),
        "reuse_legacy_chunks": sum(1 for u in units if u.source_mode == "REUSE_LEGACY"),
        "already_done_chunks": sum(1 for u in units if u.source_mode == "ALREADY_DONE"),
        "fetch_chunks": sum(1 for u in units if u.source_mode == "FETCH"),
        "unavailable_securities": sorted(set(unavailable_syms)),
        "index_fetch_chunks": sum(
            1
            for u in units
            if u.instrument_kind == INSTRUMENT_KIND_INDEX and u.source_mode == "FETCH"
        ),
        "equity_fetch_chunks": sum(
            1
            for u in units
            if u.instrument_kind == INSTRUMENT_KIND_EQUITY and u.source_mode == "FETCH"
        ),
        "from_date": from_date.isoformat(),
        "to_date": to_date.isoformat(),
        "warmup_days": warmup_days,
        "estimated_api_calls_including_bod": (
            sum(1 for u in units if u.source_mode == "FETCH") + 2
        ),
    }
    return units, counts


def _write_checkpoint(path: Path, payload: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="NIFTY 50 point-in-time historical 5m backfill.")
    p.add_argument("--from-date", type=_parse_date, default=date(2022, 1, 1))
    p.add_argument("--to-date", type=_parse_date, default=date(2027, 1, 1))
    p.add_argument("--warmup-days", type=int, default=0)
    p.add_argument("--max-requests", type=int, default=None, help="Cap live API requests this run")
    p.add_argument("--batch-checkpoint", type=int, default=50)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--reuse-only", action="store_true", help="Ingest reused legacy chunks only")
    p.add_argument("--only-index", action="store_true", help="Fetch/ingest NSE_INDEX|Nifty 50 only")
    p.add_argument("--data-dir", type=Path, default=None)
    p.add_argument("--env-file", type=Path, default=None)
    p.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY_PATH)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    env_file = (
        args.env_file
        if args.env_file is not None
        else (REPO_ROOT / ".env" if (REPO_ROOT / ".env").is_file() else None)
    )
    try:
        registry = load_nifty50_registry(args.registry)
        calendar = CompositeCalendarResolver(
            tuple(load_calendar_snapshot(p) for p in DEFAULT_CALENDAR_PATHS)
        )
        if env_file is not None and env_file.is_file():
            cfg = load_config(env_file=env_file)
            data_dir = args.data_dir or cfg.data_dir
            token = cfg.upstox_access_token
            base_url = cfg.upstox_base_url
            instruments_url = cfg.upstox_instruments_url
        else:
            data_dir = args.data_dir or (REPO_ROOT / "data")
            token = None
            base_url = "https://api.upstox.com"
            instruments_url = (
                "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"
            )
    except (ConfigurationError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    legacy_state_db = data_dir / "canonical" / "backfill_state.sqlite3"
    state_db = data_dir / "canonical" / "nifty50_backfill_state.sqlite3"
    canonical_db = data_dir / "canonical" / "nifty50_canonical_v1.sqlite3"
    checkpoint_path = data_dir / "reports" / "nifty50_backfill_checkpoint.json"

    if args.dry_run:
        units, summary = build_plan(
            registry=registry,
            from_date=args.from_date,
            to_date=args.to_date,
            data_dir=data_dir,
            legacy_state_db=legacy_state_db,
            state_store=BackfillStateStore(state_db) if state_db.is_file() else None,
            warmup_days=args.warmup_days,
        )
        print(json.dumps(summary, indent=2))
        return 0

    commit_sha = _git_head_sha()
    now_iso = datetime.now(UTC).isoformat()
    with (
        BackfillStateStore(state_db) as state_store,
        Nifty50CanonicalStore(canonical_db) as canonical_store,
    ):
        canonical_store.load_membership_registry(registry, loaded_at_utc=now_iso)
        units, plan_summary = build_plan(
            registry=registry,
            from_date=args.from_date,
            to_date=args.to_date,
            data_dir=data_dir,
            legacy_state_db=legacy_state_db,
            state_store=state_store,
            warmup_days=args.warmup_days,
        )
        if args.only_index:
            units = [u for u in units if u.instrument_kind == INSTRUMENT_KIND_INDEX]

        reused_ingested = 0
        fetched_ok = 0
        fetched_no_data = 0
        failed_retryable = 0
        failed_permanent = 0
        api_calls = 0

        # Stage 1: ingest verified legacy chunks (zero API calls!).
        for unit in units:
            if unit.source_mode != "REUSE_LEGACY":
                continue
            if (
                unit.legacy_raw_rel is None
                or unit.legacy_manifest_rel is None
                or unit.legacy_raw_sha256 is None
            ):
                raise RuntimeError(f"REUSE_LEGACY unit missing metadata: {unit.trading_symbol}")
            raw_bytes = (data_dir / unit.legacy_raw_rel).read_bytes()
            norm = normalize_raw_v2(
                raw_bytes,
                instrument_kind=unit.instrument_kind,
                instrument_key=unit.instrument_key,
                trading_symbol=unit.trading_symbol,
                provider=UPSTOX_PROVIDER_NAME,
                interval="5m",
                from_date=unit.from_date,
                to_date=unit.to_date,
                ingested_at_utc=now_iso,
                calendar=calendar,
                expected_raw_sha256=unit.legacy_raw_sha256,
            )
            canonical_store.ingest_candles(
                run_id=f"reuse:{unit.legacy_raw_sha256[:16]}",
                candles=norm.accepted,
                quarantine_records=norm.quarantine,
                raw_payload_by_index=norm.raw_payload_by_index,
                instrument_kind=unit.instrument_kind,
                provider=UPSTOX_PROVIDER_NAME,
                instrument_key=unit.instrument_key,
                trading_symbol=unit.trading_symbol,
                interval="5m",
                from_date=unit.from_date.isoformat(),
                to_date=unit.to_date.isoformat(),
                raw_file_path=unit.legacy_raw_rel,
                manifest_file_path=unit.legacy_manifest_rel,
                source_raw_sha256=unit.legacy_raw_sha256,
                retrieved_at_utc=now_iso,
                ingested_at_utc=now_iso,
                total_input_records=norm.total_input_records,
            )
            state_store.record_outcome(
                provider=UPSTOX_PROVIDER_NAME,
                instrument_key=unit.instrument_key,
                interval="5m",
                chunk=BackfillChunk(unit.from_date, unit.to_date),
                status=(
                    ChunkStatus.SUCCEEDED_NO_DATA
                    if norm.total_input_records == 0
                    else ChunkStatus.SUCCEEDED
                ),
                attempted_at_utc=now_iso,
                http_status=200,
                raw_sha256=unit.legacy_raw_sha256,
                raw_file_path=unit.legacy_raw_rel,
                manifest_file_path=unit.legacy_manifest_rel,
                retrieved_at_utc=now_iso,
            )
            reused_ingested += 1
            if reused_ingested % args.batch_checkpoint == 0:
                _write_checkpoint(
                    checkpoint_path,
                    {
                        "updated_at_utc": datetime.now(UTC).isoformat(),
                        "stage": "reuse_legacy",
                        "reused_ingested": reused_ingested,
                        "fetched_ok": fetched_ok,
                        "canonical_counts": canonical_store.count_summary(),
                    },
                )

        if args.reuse_only:
            out = {
                "stage": "reuse_only_complete",
                "reused_ingested": reused_ingested,
                "canonical_counts": canonical_store.count_summary(),
            }
            _write_checkpoint(checkpoint_path, out)
            print(json.dumps(out, indent=2))
            return 0

        if token is None:
            print(
                json.dumps({"status": "AUTH_REQUIRED", "reused_ingested": reused_ingested}),
                file=sys.stderr,
            )
            return 2

        limiter = RollingRateLimiter(
            max_per_second=8,
            max_per_minute=250,
            max_per_30_minutes=1400,
        )
        fetch_units = [u for u in units if u.source_mode == "FETCH"]
        if args.max_requests is not None:
            fetch_units = fetch_units[: args.max_requests]

        with UpstoxProvider(
            access_token=token,
            base_url=base_url,
            instruments_url=instruments_url,
        ) as provider:
            eq_master = provider.get_instruments().instruments
            idx_master = provider.get_index_instruments().instruments
            halted = False
            halt_reason: str | None = None

            for idx, unit in enumerate(fetch_units, start=1):
                limiter.acquire()
                attempt_ts = datetime.now(UTC).isoformat()
                ch = BackfillChunk(unit.from_date, unit.to_date)
                try:
                    if unit.instrument_kind == INSTRUMENT_KIND_INDEX:
                        res_idx = provider.get_index_historical_candles(
                            instrument_key=unit.instrument_key,
                            interval="5m",
                            from_date=unit.from_date,
                            to_date=unit.to_date,
                            indices=idx_master,
                        )
                        raw_body = res_idx.raw_body
                        http_status = res_idx.http_status
                        retrieved_at = res_idx.retrieved_at_utc
                    else:
                        res_eq = provider.get_historical_candles(
                            instrument_key=unit.instrument_key,
                            interval="5m",
                            from_date=unit.from_date,
                            to_date=unit.to_date,
                            instruments=eq_master,
                        )
                        raw_body = res_eq.raw_body
                        http_status = res_eq.http_status
                        retrieved_at = res_eq.retrieved_at_utc
                    api_calls += 1
                except (AuthenticationError, PermissionDeniedError) as exc:
                    state_store.record_outcome(
                        provider=UPSTOX_PROVIDER_NAME,
                        instrument_key=unit.instrument_key,
                        interval="5m",
                        chunk=ch,
                        status=ChunkStatus.FAILED_PERMANENT,
                        attempted_at_utc=attempt_ts,
                        error_type=type(exc).__name__,
                        error_message=str(exc),
                    )
                    failed_permanent += 1
                    halted = True
                    halt_reason = f"{type(exc).__name__}: {exc}"
                    break
                except ProviderContractError as exc:
                    state_store.record_outcome(
                        provider=UPSTOX_PROVIDER_NAME,
                        instrument_key=unit.instrument_key,
                        interval="5m",
                        chunk=ch,
                        status=ChunkStatus.FAILED_PERMANENT,
                        attempted_at_utc=attempt_ts,
                        error_type=type(exc).__name__,
                        error_message=str(exc),
                    )
                    failed_permanent += 1
                    continue
                except (RateLimitError, TransientProviderError) as exc:
                    state_store.record_outcome(
                        provider=UPSTOX_PROVIDER_NAME,
                        instrument_key=unit.instrument_key,
                        interval="5m",
                        chunk=ch,
                        status=ChunkStatus.FAILED_RETRYABLE,
                        attempted_at_utc=attempt_ts,
                        error_type=type(exc).__name__,
                        error_message=str(exc),
                    )
                    failed_retryable += 1
                    continue

                safe_key = _safe_slug(unit.instrument_key)
                sub = (
                    "nifty50_index"
                    if unit.instrument_kind == INSTRUMENT_KIND_INDEX
                    else "nifty50_eq"
                )
                fname = (
                    f"{safe_key}_5m_{unit.from_date.isoformat()}_{unit.to_date.isoformat()}.json"
                )
                raw_path = _content_addressed_path(
                    data_dir / "raw" / UPSTOX_PROVIDER_NAME / sub / fname, raw_body
                )
                raw_sha = save_raw_bytes(raw_path, raw_body)
                raw_rel = str(raw_path.relative_to(data_dir))
                man_fname = (
                    f"historical_{UPSTOX_PROVIDER_NAME}_{safe_key}_5m_"
                    f"{unit.from_date.isoformat()}_{unit.to_date.isoformat()}.json"
                )
                man_path = write_manifest_artifact(
                    data_dir / "manifests" / sub / man_fname,
                    {
                        "schema_version": "1.0",
                        "provider": UPSTOX_PROVIDER_NAME,
                        "api_version": UPSTOX_API_VERSION,
                        "endpoint_identifier": UPSTOX_HISTORICAL_ENDPOINT_TEMPLATE,
                        "instrument_kind": unit.instrument_kind,
                        "instrument_key": unit.instrument_key,
                        "symbol": unit.trading_symbol,
                        "interval": "5m",
                        "from_date": unit.from_date.isoformat(),
                        "to_date": unit.to_date.isoformat(),
                        "http_status": http_status,
                        "retrieved_at_utc": retrieved_at,
                        "raw_file_path": raw_rel,
                        "sha256": raw_sha,
                        "universe_registry_version": registry.registry_version,
                        "universe_registry_sha256": registry.registry_sha256,
                        "source_commit_sha": commit_sha,
                    },
                )
                man_rel = str(man_path.relative_to(data_dir))
                norm = normalize_raw_v2(
                    raw_body,
                    instrument_kind=unit.instrument_kind,
                    instrument_key=unit.instrument_key,
                    trading_symbol=unit.trading_symbol,
                    provider=UPSTOX_PROVIDER_NAME,
                    interval="5m",
                    from_date=unit.from_date,
                    to_date=unit.to_date,
                    ingested_at_utc=attempt_ts,
                    calendar=calendar,
                    expected_raw_sha256=raw_sha,
                )
                canonical_store.ingest_candles(
                    run_id=f"hist:{raw_sha[:16]}:{unit.from_date.isoformat()}",
                    candles=norm.accepted,
                    quarantine_records=norm.quarantine,
                    raw_payload_by_index=norm.raw_payload_by_index,
                    instrument_kind=unit.instrument_kind,
                    provider=UPSTOX_PROVIDER_NAME,
                    instrument_key=unit.instrument_key,
                    trading_symbol=unit.trading_symbol,
                    interval="5m",
                    from_date=unit.from_date.isoformat(),
                    to_date=unit.to_date.isoformat(),
                    raw_file_path=raw_rel,
                    manifest_file_path=man_rel,
                    source_raw_sha256=raw_sha,
                    retrieved_at_utc=retrieved_at,
                    ingested_at_utc=attempt_ts,
                    total_input_records=norm.total_input_records,
                )
                ch_status = (
                    ChunkStatus.SUCCEEDED_NO_DATA
                    if norm.total_input_records == 0
                    else ChunkStatus.SUCCEEDED
                )
                state_store.record_outcome(
                    provider=UPSTOX_PROVIDER_NAME,
                    instrument_key=unit.instrument_key,
                    interval="5m",
                    chunk=ch,
                    status=ch_status,
                    attempted_at_utc=attempt_ts,
                    http_status=http_status,
                    raw_sha256=raw_sha,
                    raw_file_path=raw_rel,
                    manifest_file_path=man_rel,
                    retrieved_at_utc=retrieved_at,
                )
                if ch_status == ChunkStatus.SUCCEEDED_NO_DATA:
                    fetched_no_data += 1
                else:
                    fetched_ok += 1

                if idx % args.batch_checkpoint == 0 or idx == len(fetch_units):
                    _write_checkpoint(
                        checkpoint_path,
                        {
                            "updated_at_utc": datetime.now(UTC).isoformat(),
                            "stage": "live_fetch",
                            "progress": f"{idx}/{len(fetch_units)}",
                            "reused_ingested": reused_ingested,
                            "fetched_ok": fetched_ok,
                            "fetched_no_data": fetched_no_data,
                            "failed_retryable": failed_retryable,
                            "failed_permanent": failed_permanent,
                            "api_calls": api_calls,
                            "halted": halted,
                            "halt_reason": halt_reason,
                            "last_unit": f"{unit.trading_symbol} {unit.from_date}..{unit.to_date}",
                            "canonical_counts": canonical_store.count_summary(),
                        },
                    )
                    print(
                        f"[{idx}/{len(fetch_units)}] {unit.trading_symbol} "
                        f"{unit.from_date}..{unit.to_date} ok={fetched_ok} "
                        f"empty={fetched_no_data} fail_r={failed_retryable} "
                        f"fail_p={failed_permanent}",
                        flush=True,
                    )

        final = {
            "stage": "completed" if not halted else "halted",
            "halt_reason": halt_reason,
            "plan_summary": plan_summary,
            "reused_ingested": reused_ingested,
            "fetched_ok": fetched_ok,
            "fetched_no_data": fetched_no_data,
            "failed_retryable": failed_retryable,
            "failed_permanent": failed_permanent,
            "api_calls": api_calls,
            "canonical_counts": canonical_store.count_summary(),
        }
        _write_checkpoint(checkpoint_path, final)
        print(json.dumps(final, indent=2))
        return 0 if (not halted and failed_retryable == 0 and failed_permanent == 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())
