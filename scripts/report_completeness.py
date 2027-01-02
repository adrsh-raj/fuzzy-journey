#!/usr/bin/env python3
"""Offline CLI generating reproducible JSON (+ optional CSV) completeness reports."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from fuzzy_journey.data.ingestion import BackfillChunkRecord, BackfillStateStore
from fuzzy_journey.data.storage import SQLiteCanonicalStore
from fuzzy_journey.data.validation import (
    CalendarError,
    evaluate_completeness,
    load_calendar_snapshot,
    write_completeness_report,
)


def _parse_date(raw: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid YYYY-MM-DD date: {raw}") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Evaluate offline historical data completeness against a versioned calendar."
    )
    parser.add_argument("--instrument-key", required=True, help="NSE_EQ|<ISIN>")
    parser.add_argument("--symbol", default=None, help="Optional trading symbol label")
    parser.add_argument("--isin", default=None, help="Optional ISIN label")
    parser.add_argument("--interval", default="5m", help="Bar interval (default: 5m)")
    parser.add_argument("--from-date", type=_parse_date, required=True, help="Start YYYY-MM-DD")
    parser.add_argument("--to-date", type=_parse_date, required=True, help="End YYYY-MM-DD")
    parser.add_argument(
        "--db-path",
        type=Path,
        required=True,
        help="Path to canonical SQLite database",
    )
    parser.add_argument(
        "--state-db",
        type=Path,
        default=None,
        help="Optional backfill state SQLite database path",
    )
    parser.add_argument(
        "--calendar-snapshot",
        type=Path,
        default=None,
        help="Optional versioned TradingCalendarSnapshot JSON path",
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        default=None,
        help="Optional path to write JSON completeness report (+ detached .sha256)",
    )
    parser.add_argument(
        "--output-csv",
        type=Path,
        default=None,
        help="Optional path to write per-session CSV completeness report",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        snapshot = (
            load_calendar_snapshot(args.calendar_snapshot)
            if args.calendar_snapshot is not None
            else None
        )
        with SQLiteCanonicalStore(args.db_path) as store:
            candles = store.fetch_canonical_candles(instrument_key=args.instrument_key)
            quarantine = store.fetch_quarantine_records(instrument_key=args.instrument_key)
        chunks: tuple[BackfillChunkRecord, ...] = ()
        if args.state_db is not None and args.state_db.is_file():
            with BackfillStateStore(args.state_db) as state_store:
                chunks = state_store.fetch_chunks(
                    instrument_key=args.instrument_key,
                    interval=args.interval,
                )
        report = evaluate_completeness(
            instrument_key=args.instrument_key,
            interval=args.interval,
            from_date=args.from_date,
            to_date=args.to_date,
            candles=candles,
            calendar_snapshot=snapshot,
            quarantine_records=quarantine,
            chunks=chunks,
            trading_symbol=args.symbol,
            isin=args.isin,
        )
        if args.output_json is not None:
            write_completeness_report(
                report,
                json_path=args.output_json,
                csv_path=args.output_csv,
            )
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
        return 0 if report.final_status == "COMPLETE" else 1
    except (CalendarError, ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
