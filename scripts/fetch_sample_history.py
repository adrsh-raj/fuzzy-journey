#!/usr/bin/env python3
"""Controlled Phase 1 CLI for Upstox instrument master and 5m historical samples.

Behavior:
- Auto-loads ``./.env`` when present (unless ``--env-file`` is explicitly supplied).
  OS environment variables always override values from ``.env``.
- Output directory resolution:
  1. Explicit ``--output-dir`` wins.
  2. Otherwise uses configured ``FUZZY_JOURNEY_DATA_DIR``.
  3. Only for public ``--instruments-only`` mode when mandatory app config is absent,
     falls back to ``./data`` (reported as ``output_dir_source: "fallback_default"``).
- Every historical fetch (including direct ``--instrument-key``) validates membership
  in the official Upstox ``NSE_EQ``/``EQ``/``NSE`` instrument master.
- Never prints bearer tokens, API secrets, or HTTP Authorization headers.

Examples:
  # Public unauthenticated BOD instrument master fetch + watchlist resolution
  uv run --no-sync python scripts/fetch_sample_history.py --instruments-only

  # Local-only authenticated smoke test (loads ./.env automatically when present)
  uv run --no-sync python scripts/fetch_sample_history.py \\
    --symbol RELIANCE --interval 5m --from-date 2026-12-01 --to-date 2026-12-10 --smoke-test
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Sequence
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fuzzy_journey.config import (
    DEFAULT_UPSTOX_BASE_URL,
    DEFAULT_UPSTOX_INSTRUMENTS_URL,
    UPSTOX_TOKEN_ENV_VARS,
    ConfigurationError,
    SecretValue,
    discover_credential_env_vars,
    load_config,
    load_env_file,
    validate_upstox_base_url,
    validate_upstox_instruments_url,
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
    resolve_instrument_by_key,
    resolve_watchlist,
)
from fuzzy_journey.data.providers import (
    AuthenticationError,
    ProviderError,
    UpstoxProvider,
)

INSTRUMENTS_ONLY_FALLBACK_DIR = Path("./data")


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
    parser.add_argument(
        "--instrument-key",
        help="Upstox NSE_EQ|<ISIN> key (still verified against the official NSE EQ master)",
    )
    parser.add_argument("--interval", default="5m", help="Bar interval (Phase 1: 5m only)")
    parser.add_argument("--from-date", type=_parse_date, help="Start date (YYYY-MM-DD)")
    parser.add_argument("--to-date", type=_parse_date, help="End date (YYYY-MM-DD)")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Optional override for output directory (defaults to FUZZY_JOURNEY_DATA_DIR)",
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
        help="Optional .env file path (defaults to ./.env when present; never committed)",
    )
    return parser


def _resolve_env_file(explicit: Path | None) -> Path | None:
    if explicit is not None:
        return explicit
    default_env = Path(".env")
    return default_env if default_env.is_file() else None


def _is_git_sha(value: str) -> bool:
    return len(value) == 40 and all(ch in "0123456789abcdef" for ch in value)


def _detect_source_commit_sha() -> str | None:
    git_dir = Path(__file__).resolve().parents[1] / ".git"
    head_file = git_dir / "HEAD"
    if not head_file.is_file():
        return None
    try:
        head = head_file.read_text(encoding="utf-8").strip()
        if not head.startswith("ref: "):
            return head if _is_git_sha(head) else None
        ref = head[5:].strip()
        if ".." in ref or ref.startswith("/"):
            return None
        ref_file = git_dir / ref
        if ref_file.is_file():
            sha = ref_file.read_text(encoding="utf-8").strip()
            return sha if _is_git_sha(sha) else None
        packed_refs = git_dir / "packed-refs"
        if packed_refs.is_file():
            for line in packed_refs.read_text(encoding="utf-8").splitlines():
                if not line or line.startswith(("#", "^")):
                    continue
                parts = line.split(" ", 1)
                if len(parts) == 2 and parts[1].strip() == ref:
                    sha = parts[0].strip()
                    return sha if _is_git_sha(sha) else None
    except OSError:
        return None
    return None


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.interval != "5m":
        print("Error: Only interval '5m' is supported in Phase 1.", file=sys.stderr)
        return 2

    env_file = _resolve_env_file(args.env_file)
    # Fail loudly on malformed .env even in --instruments-only mode.
    if env_file is not None:
        try:
            load_env_file(env_file)
        except ConfigurationError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

    access_token: SecretValue | None = None
    token_source: str | None = None
    output_dir: Path
    output_dir_source: str
    try:
        config = load_config(env_file=env_file)
        access_token = config.upstox_access_token
        token_source = config.upstox_token_source
        base_url = config.upstox_base_url
        instruments_url = config.upstox_instruments_url
        if args.output_dir is not None:
            output_dir = args.output_dir
            output_dir_source = "cli_override"
        else:
            output_dir = config.data_dir
            output_dir_source = "config_data_dir"
    except ConfigurationError as exc:
        if not args.instruments_only:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        message = str(exc)
        prefix = "Invalid configuration: "
        parts = message.removeprefix(prefix).split("; ") if message.startswith(prefix) else []
        only_missing_required = bool(parts) and all(
            part.startswith(("FUZZY_JOURNEY_ENV is required", "FUZZY_JOURNEY_DATA_DIR is required"))
            for part in parts
        )
        if not only_missing_required:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        base_url = validate_upstox_base_url(DEFAULT_UPSTOX_BASE_URL)
        instruments_url = validate_upstox_instruments_url(DEFAULT_UPSTOX_INSTRUMENTS_URL)
        if args.output_dir is not None:
            output_dir = args.output_dir
            output_dir_source = "cli_override"
        else:
            output_dir = INSTRUMENTS_ONLY_FALLBACK_DIR
            output_dir_source = "fallback_default"

    source_commit_sha = _detect_source_commit_sha()
    try:
        with UpstoxProvider(
            access_token=access_token,
            base_url=base_url,
            instruments_url=instruments_url,
        ) as provider:
            if args.instruments_only:
                ingested = fetch_and_persist_instruments(
                    provider,
                    output_dir=output_dir,
                    source_commit_sha=source_commit_sha,
                )
                symbols = load_watchlist(args.watchlist)
                resolved, unresolved = resolve_watchlist(symbols, ingested.instruments)
                status_counts = Counter(rec.cas_eligible_status for rec in ingested.instruments)
                output: dict[str, object] = {
                    "http_status": ingested.http_status,
                    "output_dir": str(output_dir),
                    "output_dir_source": output_dir_source,
                    "source_commit_sha": source_commit_sha,
                    "total_raw_records": ingested.total_raw_records,
                    "nse_eq_count": len(ingested.instruments),
                    "cas_eligible_counts": {
                        "eligible": status_counts.get("eligible", 0),
                        "not_eligible": status_counts.get("not_eligible", 0),
                        "missing": status_counts.get("missing", 0),
                        "malformed": status_counts.get("malformed", 0),
                    },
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
                            "cas_eligible": rec.cas_eligible,
                            "cas_eligible_status": rec.cas_eligible_status,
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
                            "reason": "Missing Upstox bearer token.",
                            "expected_env_vars": list(UPSTOX_TOKEN_ENV_VARS),
                            "matching_env_var_names_found": found,
                        },
                        indent=2,
                    ),
                    file=sys.stderr,
                )
                return 2

            # Always resolve against the official NSE_EQ/EQ/NSE instrument master.
            master = fetch_and_persist_instruments(
                provider,
                output_dir=output_dir,
                source_commit_sha=source_commit_sha,
            )
            resolved_symbol = args.symbol.strip().upper() if args.symbol else None
            provided_key = args.instrument_key.strip() if args.instrument_key else None

            if resolved_symbol is not None:
                record = resolve_instrument(resolved_symbol, master.instruments)
                if provided_key is not None:
                    key_record = resolve_instrument_by_key(provided_key, master.instruments)
                    if key_record.instrument_key != record.instrument_key:
                        print(
                            "Error: Provided --instrument-key does not match resolved symbol.",
                            file=sys.stderr,
                        )
                        return 2
            elif provided_key is not None:
                record = resolve_instrument_by_key(provided_key, master.instruments)
                resolved_symbol = record.trading_symbol
            else:
                print("Error: Unable to determine instrument.", file=sys.stderr)
                return 2

            sample = fetch_and_persist_sample_history(
                provider,
                instrument_key=record.instrument_key,
                symbol=resolved_symbol,
                interval=args.interval,
                from_date=args.from_date,
                to_date=args.to_date,
                output_dir=output_dir,
                instruments=master.instruments,
                cas_eligible=record.cas_eligible,
                cas_eligible_status=record.cas_eligible_status,
                cas_eligible_as_of_date=(
                    datetime.fromisoformat(record.downloaded_at.replace("Z", "+00:00"))
                    .astimezone(ZoneInfo("Asia/Kolkata"))
                    .date()
                ),
                historical_cas_eligibility_confirmed=False,
                source_commit_sha=source_commit_sha,
            )
            vr = sample.validation_report
            summary: dict[str, object] = {
                "http_status": sample.http_status,
                "output_dir": str(output_dir),
                "output_dir_source": output_dir_source,
                "source_commit_sha": sample.manifest.source_commit_sha,
                "token_source": token_source,
                "instrument_key": record.instrument_key,
                "symbol": resolved_symbol,
                "cas_eligible": record.cas_eligible,
                "cas_eligible_status": record.cas_eligible_status,
                "cas_eligible_as_of_date": vr.cas_eligible_as_of_date,
                "historical_cas_eligibility_status": vr.historical_cas_eligibility_status,
                "session_classification_version": vr.session_classification_version,
                "session_schedule_ids": list(vr.session_schedule_ids),
                "interval": args.interval,
                "from_date": args.from_date.isoformat(),
                "to_date": args.to_date.isoformat(),
                "record_count": sample.manifest.record_count,
                "accepted_records": vr.accepted_records,
                "rejected_records": vr.rejected_records,
                "continuous_records": vr.continuous_session.total_records,
                "continuous_accepted_records": vr.continuous_session.accepted_records,
                "continuous_rejected_records": vr.continuous_session.rejected_records,
                "continuous_zero_volume_records": vr.continuous_session.zero_volume_records,
                "continuous_missing_interval_count": len(
                    vr.continuous_session.expected_missing_intervals
                ),
                "closing_auction_records": vr.closing_auction_session.total_records,
                "closing_auction_accepted_records": vr.closing_auction_session.accepted_records,
                "closing_auction_rejected_records": vr.closing_auction_session.rejected_records,
                "closing_auction_zero_volume_records": (
                    vr.closing_auction_session.zero_volume_records
                ),
                "closing_auction_missing_interval_count": len(
                    vr.closing_auction_session.expected_missing_intervals
                ),
                "unclassified_extended_records": vr.unclassified_extended_session.total_records,
                "unclassified_extended_zero_volume_records": (
                    vr.unclassified_extended_session.zero_volume_records
                ),
                "unclassified_extended_coverage_status": (
                    vr.unclassified_extended_session.coverage_status
                ),
                "ambiguous_cas_window_count": len(vr.ambiguous_cas_window_timestamps),
                "outside_session_count": len(vr.outside_session_timestamps),
                "received_order": vr.received_order,
                "sorted_for_validation": vr.sorted_for_validation,
                "coverage_status": vr.coverage_status,
                "missing_trading_dates": list(vr.missing_trading_dates),
                "validation_is_valid": vr.is_valid,
                "duplicate_count": len(vr.duplicate_timestamps),
                "missing_interval_count": len(vr.expected_missing_intervals),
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
