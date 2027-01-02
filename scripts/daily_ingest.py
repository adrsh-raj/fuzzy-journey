#!/usr/bin/env python3
"""Idempotent daily incremental 5-minute ingestion CLI for NIFTY 50 (equities + index).

Examples:
  uv run --no-sync python scripts/daily_ingest.py --universe nifty50 --interval 5m --dry-run
  uv run --no-sync python scripts/daily_ingest.py --universe nifty50 --interval 5m --status
  uv run --no-sync python scripts/daily_ingest.py --universe nifty50 --interval 5m \
    --as-of-date 2027-01-01 --dry-run
  uv run --no-sync python scripts/daily_ingest.py --universe nifty50 --interval 5m
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Sequence
from datetime import UTC, date, datetime, time
from pathlib import Path

from fuzzy_journey.config import (
    ConfigurationError,
    load_config,
    load_env_file,
)
from fuzzy_journey.data.ingestion.daily import (
    DEFAULT_CUTOFF_IST,
    DailyLockError,
    DailyStateStore,
    run_daily_ingest,
)
from fuzzy_journey.data.providers import UpstoxProvider
from fuzzy_journey.data.storage.nifty50_store import Nifty50CanonicalStore
from fuzzy_journey.data.universes import UniverseRegistryError, load_nifty50_registry
from fuzzy_journey.data.validation.calendar import (
    CalendarError,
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


def _parse_date(raw: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid YYYY-MM-DD date: {raw}") from exc


def _parse_cutoff(raw: str) -> time:
    try:
        parsed = time.fromisoformat(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid HH:MM IST cutoff: {raw}") from exc
    if parsed.tzinfo is not None:
        raise argparse.ArgumentTypeError("cutoff-ist must be naive HH:MM local IST time.")
    return parsed


def _git_head_sha() -> str | None:
    import shutil

    git_bin = shutil.which("git")
    if git_bin is None:
        return None
    try:
        out = subprocess.check_output(  # noqa: S603 - fixed read-only git rev-parse
            [git_bin, "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        return out or None
    except (OSError, subprocess.SubprocessError):
        return None


def _default_data_dir(env_file: Path | None) -> Path:
    if env_file is not None and env_file.is_file():
        cfg = load_config(env_file=env_file)
        return cfg.data_dir
    try:
        return load_config().data_dir
    except ConfigurationError:
        return REPO_ROOT / "data"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Daily incremental 5-minute NIFTY 50 (equities + index) ingestion engine."
    )
    parser.add_argument("--universe", default="nifty50", help="Universe id (nifty50 only)")
    parser.add_argument("--interval", default="5m", help="Bar interval (5m only)")
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY_PATH)
    parser.add_argument("--calendar", type=Path, action="append", default=None)
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--state-db", type=Path, default=None)
    parser.add_argument("--canonical-db", type=Path, default=None)
    parser.add_argument("--env-file", type=Path, default=None)
    parser.add_argument("--as-of-date", type=_parse_date, default=None)
    parser.add_argument("--start-date", type=_parse_date, default=None)
    parser.add_argument("--refetch-date", type=_parse_date, default=None)
    parser.add_argument("--cutoff-ist", type=_parse_cutoff, default=DEFAULT_CUTOFF_IST)
    parser.add_argument("--dry-run", action="store_true", help="Zero network calls, zero writes")
    parser.add_argument("--status", action="store_true", help="Read-only status report")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.universe != "nifty50":
        print("Error: Only --universe nifty50 is supported.", file=sys.stderr)
        return 2
    if args.interval != "5m":
        print("Error: Only --interval 5m is supported.", file=sys.stderr)
        return 2

    env_file = (
        args.env_file
        if args.env_file is not None
        else (REPO_ROOT / ".env" if (REPO_ROOT / ".env").is_file() else None)
    )
    try:
        registry = load_nifty50_registry(args.registry)
        cal_paths = tuple(args.calendar) if args.calendar else DEFAULT_CALENDAR_PATHS
        calendar = CompositeCalendarResolver(tuple(load_calendar_snapshot(p) for p in cal_paths))
        data_dir = args.data_dir if args.data_dir is not None else _default_data_dir(env_file)
    except (UniverseRegistryError, CalendarError, ConfigurationError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    state_db = (
        args.state_db
        if args.state_db is not None
        else (data_dir / "canonical" / "nifty50_daily_state.sqlite3")
    )
    canonical_db = (
        args.canonical_db
        if args.canonical_db is not None
        else (data_dir / "canonical" / "nifty50_canonical_v2.sqlite3")
    )

    if args.status:
        with DailyStateStore(state_db) as store:
            status = store.get_status_ro()
        with Nifty50CanonicalStore(canonical_db) as cstore:
            canonical_counts = cstore.count_summary()
        print(
            json.dumps(
                {
                    "mode": "status",
                    "universe": "nifty50",
                    "interval": "5m",
                    "registry_version": registry.registry_version,
                    "registry_sha256": registry.registry_sha256,
                    "calendar_version": calendar.calendar_version,
                    "state_db": str(state_db),
                    "canonical_db": str(canonical_db),
                    "daily_state": status,
                    "canonical_counts": canonical_counts,
                },
                indent=2,
            )
        )
        return 0

    now_utc = datetime.now(UTC)
    if args.dry_run:
        with DailyStateStore(state_db) as store:
            result = run_daily_ingest(
                provider=None,
                registry=registry,
                calendar=calendar,
                output_dir=data_dir,
                state_store=store,
                canonical_store=None,
                now_utc=now_utc,
                cutoff_ist=args.cutoff_ist,
                as_of_date=args.as_of_date,
                start_date=args.start_date,
                refetch_date=args.refetch_date,
                dry_run=True,
                source_commit_sha=_git_head_sha(),
            )
        print(json.dumps(result.to_dict(), indent=2))
        return result.exit_code

    try:
        if env_file is not None:
            load_env_file(env_file)
        config = load_config(env_file=env_file)
    except ConfigurationError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if config.upstox_access_token is None:
        print(
            json.dumps(
                {
                    "mode": "auth_required",
                    "status": "AUTH_REQUIRED",
                    "reason": "Missing Upstox bearer token in environment/.env.",
                },
                indent=2,
            ),
            file=sys.stderr,
        )
        return 2

    try:
        with (
            UpstoxProvider(
                access_token=config.upstox_access_token,
                base_url=config.upstox_base_url,
                instruments_url=config.upstox_instruments_url,
            ) as provider,
            DailyStateStore(state_db) as state_store,
            Nifty50CanonicalStore(canonical_db) as canonical_store,
        ):
            eq_master = provider.get_instruments().instruments
            idx_master = provider.get_index_instruments().instruments
            result = run_daily_ingest(
                provider=provider,
                registry=registry,
                calendar=calendar,
                output_dir=data_dir,
                state_store=state_store,
                canonical_store=canonical_store,
                now_utc=now_utc,
                cutoff_ist=args.cutoff_ist,
                as_of_date=args.as_of_date,
                start_date=args.start_date,
                refetch_date=args.refetch_date,
                dry_run=False,
                equity_instruments=eq_master,
                index_instruments=idx_master,
                secrets_to_redact=config.secret_values(),
                source_commit_sha=_git_head_sha(),
            )
        print(json.dumps(result.to_dict(), indent=2))
        return result.exit_code
    except DailyLockError as exc:
        print(json.dumps({"mode": "locked", "error": str(exc)}, indent=2), file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
