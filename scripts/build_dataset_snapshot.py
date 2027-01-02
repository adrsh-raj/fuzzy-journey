#!/usr/bin/env python3
"""Offline CLI generating a deterministic hash-addressable dataset snapshot manifest."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from fuzzy_journey.data.canonical.normalizer import load_phase1_manifest
from fuzzy_journey.data.canonical.snapshot import build_dataset_snapshot, write_dataset_snapshot
from fuzzy_journey.data.ingestion import BackfillChunkRecord, BackfillStateStore
from fuzzy_journey.data.instruments import load_watchlist
from fuzzy_journey.data.storage import SQLiteCanonicalStore
from fuzzy_journey.data.validation import (
    CalendarError,
    CompletenessReport,
    TradingCalendarSnapshot,
    evaluate_completeness,
    load_calendar_snapshot,
)


def _parse_date(raw: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid YYYY-MM-DD date: {raw}") from exc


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
        help="Versioned TradingCalendarSnapshot JSON path (repeatable)",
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
    parser.add_argument("--source-commit-sha", default=None, help="Exact Git commit SHA")
    parser.add_argument("--output-json", type=Path, default=None, help="Optional snapshot JSON out")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        symbols = load_watchlist(args.watchlist)
        calendars: list[TradingCalendarSnapshot] = [
            load_calendar_snapshot(p) for p in args.calendar_snapshot
        ]
        raw_shas: set[str] = set()
        manifest_shas: set[str] = set()
        symbol_to_key: dict[str, str] = {}

        manifests_dir = args.data_dir / "manifests"
        if manifests_dir.is_dir():
            for mf in sorted(manifests_dir.glob("historical_*.json")):
                if mf.name.endswith(".validation.json"):
                    continue
                try:
                    ref = load_phase1_manifest(
                        mf,
                        data_dir=args.data_dir,
                        allow_unsigned_manifest=True,
                    )
                except ValueError:
                    continue
                raw_shas.add(ref.raw_sha256)
                manifest_shas.add(ref.manifest_semantic_sha256)
                if ref.trading_symbol:
                    symbol_to_key[ref.trading_symbol] = ref.instrument_key

        with SQLiteCanonicalStore(args.db_path) as store:
            candles = store.fetch_canonical_candles()
            observations = store.fetch_canonical_observations()
            revisions = store.fetch_observation_revisions()
            quarantine = store.fetch_quarantine_records()

        for c in candles:
            raw_shas.add(c.source_raw_sha256)
            if c.trading_symbol and c.trading_symbol not in symbol_to_key:
                symbol_to_key[c.trading_symbol] = c.instrument_key

        chunks: tuple[BackfillChunkRecord, ...] = ()
        if args.state_db is not None and args.state_db.is_file():
            with BackfillStateStore(args.state_db) as state_store:
                chunks = state_store.fetch_chunks(interval="5m")

        cohort: list[dict[str, str]] = []
        reports: list[CompletenessReport] = []
        primary_cal = calendars[0] if len(calendars) == 1 else None
        for sym in symbols:
            key = symbol_to_key.get(sym, f"UNRESOLVED:{sym}")
            isin = key.split("|", 1)[1] if "|" in key else ""
            cohort.append({"instrument_key": key, "isin": isin, "trading_symbol": sym})
            if "|" in key:
                reports.append(
                    evaluate_completeness(
                        instrument_key=key,
                        interval="5m",
                        from_date=args.from_date,
                        to_date=args.to_date,
                        candles=[c for c in candles if c.instrument_key == key],
                        calendar_snapshot=primary_cal,
                        quarantine_records=[q for q in quarantine if q.instrument_key == key],
                        chunks=[ch for ch in chunks if ch.instrument_key == key],
                        trading_symbol=sym,
                        isin=isin,
                    )
                )

        snapshot = build_dataset_snapshot(
            provider="upstox",
            endpoint_identifier=(
                "/v3/historical-candle/{instrument_key}/minutes/{interval}/{to_date}/{from_date}"
            ),
            interval="5m",
            requested_from_date=args.from_date.isoformat(),
            requested_to_date=args.to_date.isoformat(),
            cohort=cohort,
            raw_artifact_sha256s=sorted(raw_shas),
            manifest_semantic_sha256s=sorted(manifest_shas),
            candles=candles,
            observations=observations,
            revisions=revisions,
            provider_price_basis_status=args.provider_price_basis_status,
            calendar_snapshots=calendars,
            tick_size_unit_status=args.tick_size_unit_status,
            source_commit_sha=args.source_commit_sha,
            backfill_chunks=chunks,
            completeness_reports=reports,
        )
        if args.output_json is not None:
            saved = write_dataset_snapshot(snapshot, args.output_json)
            print(f"Snapshot written: {saved}", file=sys.stderr)
        print(json.dumps(snapshot.to_dict(), indent=2, sort_keys=True))
        return 0 if snapshot.payload["final_gate_status"] == "PASS" else 1
    except (CalendarError, ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
