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
from fuzzy_journey.data.models import InstrumentIdentityChange, InstrumentLifecycle
from fuzzy_journey.data.storage import SQLiteCanonicalStore
from fuzzy_journey.data.validation import (
    CalendarError,
    CompositeCalendarResolver,
    evaluate_completeness,
    load_calendar_snapshot,
    write_completeness_report,
)


def _parse_date(raw: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid YYYY-MM-DD date: {raw}") from exc


def _load_lifecycle_json(path: Path, *, instrument_key: str) -> InstrumentLifecycle:
    """Load a verified, provenance-backed lifecycle record for exactly one instrument."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Unable to read lifecycle JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("Lifecycle JSON root must be an object.")
    if payload.get("verified") is not True:
        raise ValueError("Lifecycle JSON must explicitly set verified=true.")
    if payload.get("instrument_key") != instrument_key:
        raise ValueError("Lifecycle instrument_key does not match --instrument-key.")

    def parse_optional_date(name: str) -> date | None:
        raw = payload.get(name)
        if raw is None:
            return None
        if not isinstance(raw, str):
            raise ValueError(f"Lifecycle {name} must be an ISO YYYY-MM-DD string or null.")
        try:
            return date.fromisoformat(raw)
        except ValueError as exc:
            raise ValueError(f"Lifecycle {name} is not a valid ISO date.") from exc

    raw_changes = payload.get("identity_changes", [])
    if not isinstance(raw_changes, list):
        raise ValueError("Lifecycle identity_changes must be a list.")
    changes: list[InstrumentIdentityChange] = []
    for index, raw_change in enumerate(raw_changes):
        if not isinstance(raw_change, dict):
            raise ValueError(f"Lifecycle identity_changes[{index}] must be an object.")
        try:
            effective_date = date.fromisoformat(raw_change["effective_date"])
            change_type = raw_change["change_type"]
            previous_value = raw_change["previous_value"]
            new_value = raw_change["new_value"]
            change_source = raw_change["source"]
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(
                f"Lifecycle identity_changes[{index}] is missing required fields."
            ) from exc
        if not all(
            isinstance(value, str) and value.strip()
            for value in (change_type, previous_value, new_value, change_source)
        ):
            raise ValueError(f"Lifecycle identity_changes[{index}] requires non-empty text fields.")
        changes.append(
            InstrumentIdentityChange(
                effective_date=effective_date,
                change_type=change_type,
                previous_value=previous_value,
                new_value=new_value,
                source=change_source,
                source_sha256=raw_change.get("source_sha256"),
                notes=str(raw_change.get("notes", "")),
            )
        )

    source = payload.get("source")
    source_sha256 = payload.get("source_sha256")
    retrieved_at_utc = payload.get("retrieved_at_utc")
    if not isinstance(source, str) or not source.strip():
        raise ValueError("Lifecycle source must be a non-empty URL or reference.")
    if not isinstance(source_sha256, str) or len(source_sha256) != 64:
        raise ValueError("Lifecycle source_sha256 must be a 64-character lowercase digest.")
    if any(ch not in "0123456789abcdef" for ch in source_sha256):
        raise ValueError("Lifecycle source_sha256 must be lowercase hexadecimal.")
    if not isinstance(retrieved_at_utc, str) or not retrieved_at_utc.strip():
        raise ValueError("Lifecycle retrieved_at_utc is required.")
    lifecycle = InstrumentLifecycle(
        instrument_key=instrument_key,
        listing_date=parse_optional_date("listing_date"),
        delisting_date=parse_optional_date("delisting_date"),
        verified=True,
        source=source,
        source_sha256=source_sha256,
        retrieved_at_utc=retrieved_at_utc,
        identity_changes=tuple(changes),
        notes=str(payload.get("notes", "")),
    )
    if not lifecycle.has_verified_provenance:
        raise ValueError(
            "Lifecycle evidence requires a source URL/reference, lowercase SHA-256 digest, "
            "and timezone-aware retrieved_at_utc."
        )
    return lifecycle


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
        action="append",
        default=[],
        help="Optional versioned TradingCalendarSnapshot JSON path (repeatable for multi-year)",
    )
    parser.add_argument(
        "--lifecycle-json",
        type=Path,
        default=None,
        help="Verified InstrumentLifecycle JSON matching --instrument-key",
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
        calendar_paths: list[Path] = list(args.calendar_snapshot)
        snapshot = (
            CompositeCalendarResolver([load_calendar_snapshot(p) for p in calendar_paths])
            if calendar_paths
            else None
        )
        lifecycle = (
            _load_lifecycle_json(args.lifecycle_json, instrument_key=args.instrument_key)
            if args.lifecycle_json is not None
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
            lifecycle=lifecycle,
            quarantine_records=quarantine,
            chunks=chunks,
            trading_symbol=args.symbol,
            isin=args.isin,
        )
        if args.output_json is not None or args.output_csv is not None:
            write_completeness_report(
                report,
                json_path=args.output_json,
                csv_path=args.output_csv,
            )
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
        return 0 if report.final_status == "COMPLETE" else 1
    except (CalendarError, ValueError, OSError, KeyError, TypeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
