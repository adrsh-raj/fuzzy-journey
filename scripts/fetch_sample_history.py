#!/usr/bin/env python3
"""Controlled Phase 1 CLI for Upstox instrument master and 5m historical samples.

Examples:
  # Public unauthenticated BOD instrument master fetch + watchlist resolution
  uv run --no-sync python scripts/fetch_sample_history.py --instruments-only

  # Local-only authenticated smoke test (requires local UPSTOX_ACCESS_TOKEN)
  uv run --no-sync python scripts/fetch_sample_history.py \\
    --symbol RELIANCE --interval 5m --from-date 2026-12-01 --to-date 2026-12-10 --smoke-test

Never prints bearer tokens, API secrets, or HTTP Authorization headers.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from fuzzy_journey.config import (
    ConfigurationError,
    SecretValue,
    discover_credential_env_vars,
    load_config,
)
from fuzzy_journey.data.ingestion import (
    fetch_and_persist_instruments,
    fetch_and_persist_sample_history,
)
from fuzzy_journey.data.instruments import (
    InstrumentResolutionError,
    WatchlistError,
    load_watchlist,
    resolve_instrument,
    resolve_watchlist,
)
from fuzzy_journey.data.providers import (
    AuthenticationError,
    ProviderError,
    UpstoxProvider,
)


def _parse_date(raw: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid YYYY-MM-DD date: {raw}") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fetch Upstox BOD instruments or bounded 5m historical OHLCV samples."
    )
    parser.add_argument("--symbol", help="NSE trading symbol (resolved via instrument master)")
    parser.add_argument("--instrument-key", help="Upstox instrument_key (e.g. NSE_EQ|INE...)")
    parser.add_argument("--interval", default="5m", help="Bar interval (Phase 1: 5m only)")
    parser.add_argument("--from-date", type=_parse_date, help="Start date (YYYY-MM-DD)")
    parser.add_argument("--to-date", type=_parse_date, help="End date (YYYY-MM-DD)")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("./data"),
        help="Local gitignored output directory (default: ./data)",
    )
    parser.add_argument(
        "--watchlist",
        type=Path,
        default=Path("configs/instruments.yaml"),
        help="Path to provisional NSE cash-equity watchlist YAML",
    )
    parser.add_argument(
        "--instruments-only",
        action="store_true",
        help="Download public BOD NSE instrument master and resolve watchlist (no token needed)",
    )
    parser.add_argument(
        "--smoke-test",
        action="store_true",
        help="Print concise non-secret smoke-test summary (HTTP status and record counts)",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Optional local .env file path (never committed)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.interval != "5m":
        print("Error: Only interval '5m' is supported in Phase 1.", file=sys.stderr)
        return 2

    access_token: SecretValue | None = None
    try:
        config = load_config(env_file=args.env_file)
        access_token = config.upstox_access_token
        base_url = config.upstox_base_url
        instruments_url = config.upstox_instruments_url
    except ConfigurationError:
        # Allow --instruments-only when optional FUZZY_JOURNEY_ENV/DATA_DIR aren't exported.
        if not args.instruments_only:
            print(
                "Error: Invalid or incomplete configuration. Set FUZZY_JOURNEY_ENV and "
                "FUZZY_JOURNEY_DATA_DIR (see .env.example).",
                file=sys.stderr,
            )
            return 2
        from fuzzy_journey.config.settings import (
            DEFAULT_UPSTOX_BASE_URL,
            DEFAULT_UPSTOX_INSTRUMENTS_URL,
        )

        base_url = DEFAULT_UPSTOX_BASE_URL
        instruments_url = DEFAULT_UPSTOX_INSTRUMENTS_URL

    try:
        with UpstoxProvider(
            access_token=access_token,
            base_url=base_url,
            instruments_url=instruments_url,
        ) as provider:
            if args.instruments_only:
                ingested = fetch_and_persist_instruments(provider, output_dir=args.output_dir)
                symbols = load_watchlist(args.watchlist)
                resolved, unresolved = resolve_watchlist(symbols, ingested.instruments)
                output: dict[str, object] = {
                    "http_status": ingested.http_status,
                    "total_raw_records": ingested.total_raw_records,
                    "nse_eq_count": len(ingested.instruments),
                    "watchlist_total": len(symbols),
                    "resolved_count": len(resolved),
                    "unresolved": unresolved,
                    "resolved": {
                        sym: {
                            "instrument_key": rec.instrument_key,
                            "isin": rec.isin,
                            "name": rec.name,
                            "tick_size": rec.tick_size,
                            "lot_size": rec.lot_size,
                        }
                        for sym, rec in resolved.items()
                    },
                    "raw_path": str(ingested.raw_path),
                    "manifest_path": str(ingested.manifest_path),
                    "sha256": ingested.manifest.sha256,
                }
                print(json.dumps(output, indent=2))
                return 0 if not unresolved else 1

            if not args.from_date or not args.to_date:
                print(
                    "Error: --from-date and --to-date are required for historical fetches.",
                    file=sys.stderr,
                )
                return 2
            if not args.symbol and not args.instrument_key:
                print(
                    "Error: Specify --symbol or --instrument-key (or use --instruments-only).",
                    file=sys.stderr,
                )
                return 2
            if access_token is None:
                found = discover_credential_env_vars()
                print(
                    json.dumps(
                        {
                            "status": "NOT_VERIFIED",
                            "reason": "Missing Upstox bearer access token.",
                            "expected_env_vars": [
                                "FUZZY_JOURNEY_UPSTOX_ACCESS_TOKEN",
                                "UPSTOX_ACCESS_TOKEN",
                            ],
                            "matching_env_var_names_found": found,
                        },
                        indent=2,
                    ),
                    file=sys.stderr,
                )
                return 2

            resolved_symbol = args.symbol.strip().upper() if args.symbol else None
            instrument_key = args.instrument_key.strip() if args.instrument_key else None
            if resolved_symbol is not None:
                master = fetch_and_persist_instruments(provider, output_dir=args.output_dir)
                record = resolve_instrument(resolved_symbol, master.instruments)
                if instrument_key is not None and instrument_key != record.instrument_key:
                    print(
                        "Error: Provided --instrument-key does not match resolved symbol.",
                        file=sys.stderr,
                    )
                    return 2
                instrument_key = record.instrument_key

            if instrument_key is None:
                print("Error: Unable to determine instrument_key.", file=sys.stderr)
                return 2

            sample = fetch_and_persist_sample_history(
                provider,
                instrument_key=instrument_key,
                symbol=resolved_symbol,
                interval=args.interval,
                from_date=args.from_date,
                to_date=args.to_date,
                output_dir=args.output_dir,
            )
            summary: dict[str, object] = {
                "http_status": sample.http_status,
                "instrument_key": instrument_key,
                "symbol": resolved_symbol,
                "interval": args.interval,
                "from_date": args.from_date.isoformat(),
                "to_date": args.to_date.isoformat(),
                "record_count": sample.manifest.record_count,
                "received_order": sample.validation_report.received_order,
                "sorted_for_validation": sample.validation_report.sorted_for_validation,
                "validation_is_valid": sample.validation_report.is_valid,
                "rejected_records": sample.validation_report.rejected_records,
                "duplicate_count": len(sample.validation_report.duplicate_timestamps),
                "missing_interval_count": len(sample.validation_report.expected_missing_intervals),
                "sha256": sample.manifest.sha256,
                "raw_path": str(sample.raw_path),
                "manifest_path": str(sample.manifest_path),
                "validation_report_path": str(sample.validation_report_path),
            }
            if args.smoke_test:
                summary["smoke_test"] = True
            print(json.dumps(summary, indent=2))
            return 0 if sample.validation_report.is_valid else 1
    except (AuthenticationError, ProviderError, InstrumentResolutionError, WatchlistError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
