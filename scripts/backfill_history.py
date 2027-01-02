#!/usr/bin/env python3
"""Resumable, chunked Upstox 5m historical backfill CLI (offline plan via --dry-run).

Preserves every existing safety invariant from ``fetch_sample_history.py``:
- Auto-loads ``./.env`` when present (OS env vars always override).
- Verifies instrument membership against the official NSE_EQ/EQ/NSE master.
- Uses immutable WORM content-addressed raw artifacts and detached SHA-256 sidecars.
- Tracks chunk state and repeated deliveries in a durable local SQLite journal.
- Never prints bearer tokens, Authorization headers, or secrets.

Examples:
  # Offline plan preview (zero network calls, zero token needed, zero DB writes)
  uv run --no-sync python scripts/backfill_history.py \\
    --instrument-key NSE_EQ|INE002A01018 --from-date 2026-10-01 --to-date 2026-12-31 --dry-run
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from fuzzy_journey.config import (
    UPSTOX_TOKEN_ENV_VARS,
    ConfigurationError,
    discover_credential_env_vars,
    load_config,
    load_env_file,
)
from fuzzy_journey.data.ingestion import (
    BackfillStateStore,
    fetch_and_persist_instruments,
    plan_backfill_chunks,
    run_backfill,
)
from fuzzy_journey.data.instruments import (
    InstrumentResolutionError,
    WatchlistError,
    resolve_instrument,
    resolve_instrument_by_key,
)
from fuzzy_journey.data.providers import AuthenticationError, ProviderError, UpstoxProvider
from fuzzy_journey.data.validation import CalendarError, load_exchange_calendar_json


def _parse_date(raw: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid YYYY-MM-DD date: {raw}") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Plan or execute a chunked, resumable 5m historical backfill."
    )
    parser.add_argument("--symbol", help="NSE trading symbol (resolved via instrument master)")
    parser.add_argument("--instrument-key", help="Upstox NSE_EQ|<ISIN> key")
    parser.add_argument("--interval", default="5m", help="Bar interval (5m only)")
    parser.add_argument("--from-date", type=_parse_date, required=True, help="Start YYYY-MM-DD")
    parser.add_argument("--to-date", type=_parse_date, required=True, help="End YYYY-MM-DD")
    parser.add_argument(
        "--max-chunk-days",
        type=int,
        default=None,
        help="Optional cap on inclusive calendar days per request chunk (<= 1 month enforced)",
    )
    parser.add_argument("--data-dir", type=Path, default=None, help="Root data directory")
    parser.add_argument(
        "--state-db",
        type=Path,
        default=None,
        help="Backfill state SQLite path (defaults to <data_dir>/canonical/backfill_state.sqlite3)",
    )
    parser.add_argument(
        "--calendar-file",
        type=Path,
        default=None,
        help="Optional versioned or legacy exchange calendar JSON",
    )
    parser.add_argument(
        "--refetch-completed",
        action="store_true",
        help="Re-request already completed chunks to audit repeated/changed deliveries",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned chunks only; zero network calls, zero token required, zero writes",
    )
    parser.add_argument("--env-file", type=Path, default=None, help="Optional .env path")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.interval != "5m":
        print("Error: Only interval '5m' is supported.", file=sys.stderr)
        return 2
    if not args.symbol and not args.instrument_key:
        print("Error: Specify --symbol or --instrument-key.", file=sys.stderr)
        return 2

    try:
        chunks = plan_backfill_chunks(
            args.from_date,
            args.to_date,
            max_chunk_days=args.max_chunk_days,
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.dry_run:
        payload: dict[str, object] = {
            "mode": "dry_run",
            "interval": args.interval,
            "symbol": args.symbol.strip().upper() if args.symbol else None,
            "instrument_key": args.instrument_key.strip() if args.instrument_key else None,
            "from_date": args.from_date.isoformat(),
            "to_date": args.to_date.isoformat(),
            "chunk_count": len(chunks),
            "chunks": [
                {"from_date": ch.from_date.isoformat(), "to_date": ch.to_date.isoformat()}
                for ch in chunks
            ],
        }
        print(json.dumps(payload, indent=2))
        return 0

    env_file = (
        args.env_file
        if args.env_file is not None
        else (Path(".env") if Path(".env").is_file() else None)
    )
    try:
        if env_file is not None:
            load_env_file(env_file)
        config = load_config(env_file=env_file)
        calendar = load_exchange_calendar_json(args.calendar_file) if args.calendar_file else None
    except (ConfigurationError, CalendarError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if config.upstox_access_token is None:
        print(
            json.dumps(
                {
                    "status": "NOT_VERIFIED",
                    "reason": "Missing Upstox bearer token.",
                    "expected_env_vars": list(UPSTOX_TOKEN_ENV_VARS),
                    "matching_env_var_names_found": discover_credential_env_vars(),
                },
                indent=2,
            ),
            file=sys.stderr,
        )
        return 2

    data_dir = args.data_dir if args.data_dir is not None else config.data_dir
    state_db = (
        args.state_db
        if args.state_db is not None
        else (data_dir / "canonical" / "backfill_state.sqlite3")
    )
    try:
        with (
            UpstoxProvider(
                access_token=config.upstox_access_token,
                base_url=config.upstox_base_url,
                instruments_url=config.upstox_instruments_url,
            ) as provider,
            BackfillStateStore(state_db) as state_store,
        ):
            master = fetch_and_persist_instruments(provider, output_dir=data_dir)
            if args.symbol:
                record = resolve_instrument(args.symbol, master.instruments)
                if args.instrument_key:
                    key_rec = resolve_instrument_by_key(args.instrument_key, master.instruments)
                    if key_rec.instrument_key != record.instrument_key:
                        print(
                            "Error: --instrument-key does not match resolved --symbol.",
                            file=sys.stderr,
                        )
                        return 2
            else:
                record = resolve_instrument_by_key(args.instrument_key, master.instruments)
            summary = run_backfill(
                provider,
                state_store=state_store,
                output_dir=data_dir,
                instrument_key=record.instrument_key,
                symbol=record.trading_symbol,
                interval=args.interval,
                from_date=args.from_date,
                to_date=args.to_date,
                max_chunk_days=args.max_chunk_days,
                instruments=master.instruments,
                calendar=calendar,
                refetch_completed=bool(args.refetch_completed),
            )
            print(json.dumps(summary.to_dict(), indent=2))
            return 0 if not (summary.failed_retryable or summary.failed_permanent) else 1
    except (
        AuthenticationError,
        ProviderError,
        InstrumentResolutionError,
        WatchlistError,
    ) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
