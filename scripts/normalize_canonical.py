#!/usr/bin/env python3
"""Controlled Phase 2 CLI for normalizing Phase 1 raw historical artifacts into canonical storage.

Behavior:
- Consumes an existing Phase 1 historical manifest JSON and its immutable raw bytes.
- Never requires an Upstox token and never makes any network call.
- Safely resolves raw_file_path strictly inside data_dir and verifies raw SHA256
  before touching the database.
- Writes canonical ingestion manifests under ``<data_dir>/manifests/`` (relative
  paths only; zero absolute user paths or credentials) when not in ``--dry-run`` mode.
- ``--dry-run`` never creates or modifies the SQLite database or writes manifests.

Examples:
  # Dry-run normalization preview (zero DB writes)
  uv run --no-sync python scripts/normalize_canonical.py \\
    --manifest data/manifests/historical_upstox_NSE_EQ_INE002A01018_5m_2026-12-01_2026-12-10.json \\
    --data-dir data --dry-run

  # Transactional, idempotent ingestion into local SQLite store
  uv run --no-sync python scripts/normalize_canonical.py \\
    --manifest data/manifests/historical_upstox_NSE_EQ_INE002A01018_5m_2026-12-01_2026-12-10.json \\
    --data-dir data
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path

from fuzzy_journey.config import ConfigurationError, load_env_file
from fuzzy_journey.data.canonical import (
    DEFAULT_NORMALIZATION_VERSION,
    DEFAULT_OUTLIER_MAX_BAR_RANGE_PCT,
    CanonicalPipelineError,
    RawArtifactVerificationError,
    load_phase1_manifest,
    normalize_raw_artifact,
    resolve_and_verify_raw_artifact,
)
from fuzzy_journey.data.ingestion.pipeline import write_manifest_artifact
from fuzzy_journey.data.instruments import WatchlistError, parse_instrument_master
from fuzzy_journey.data.models import InstrumentRecord
from fuzzy_journey.data.storage import SQLiteCanonicalStore
from fuzzy_journey.data.validation import (
    CalendarError,
    ExchangeCalendar,
    load_exchange_calendar_json,
)

_SAFE_SLUG = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_slug(value: str) -> str:
    return _SAFE_SLUG.sub("_", value.strip()).strip("_") or "item"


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


def _resolve_data_dir(
    explicit: Path | None,
    *,
    manifest_path: Path,
    env_file: Path | None,
) -> Path:
    if explicit is not None:
        return explicit
    merged: dict[str, str] = {}
    if env_file is not None:
        merged.update(load_env_file(env_file))
    raw_env_dir = os.environ.get("FUZZY_JOURNEY_DATA_DIR") or merged.get("FUZZY_JOURNEY_DATA_DIR")
    if raw_env_dir and raw_env_dir.strip():
        return Path(raw_env_dir.strip())
    resolved_manifest = manifest_path.resolve()
    if resolved_manifest.parent.name == "manifests":
        return resolved_manifest.parent.parent
    return Path("./data")


def _load_calendar(path: Path | None) -> ExchangeCalendar | None:
    if path is None:
        return None
    try:
        return load_exchange_calendar_json(path)
    except CalendarError as exc:
        raise CanonicalPipelineError(str(exc)) from exc


def _load_instruments_master(path: Path | None) -> tuple[InstrumentRecord, ...] | None:
    if path is None:
        return None
    if not path.is_file():
        raise RawArtifactVerificationError(f"Instrument master file not found: {path.name}.")
    try:
        raw = path.read_bytes()
        records, _ = parse_instrument_master(
            raw,
            source_url="local_verified_bod_snapshot",
            downloaded_at="1970-01-01T00:00:00+00:00",
        )
    except (OSError, WatchlistError) as exc:
        raise RawArtifactVerificationError(f"Failed to parse instrument master: {exc}") from exc
    return records


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Normalize an existing Phase 1 raw historical artifact into canonical SQLite."
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        required=True,
        help="Path to a Phase 1 historical manifest JSON file",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Root data directory with raw/ and manifests/ (defaults to FUZZY_JOURNEY_DATA_DIR)",
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=None,
        help="SQLite DB path (defaults to <data_dir>/canonical/fuzzy_journey.sqlite3)",
    )
    parser.add_argument(
        "--normalization-version",
        default=DEFAULT_NORMALIZATION_VERSION,
        help=f"Explicit canonical normalization version (default: {DEFAULT_NORMALIZATION_VERSION})",
    )
    parser.add_argument(
        "--outlier-max-range-pct",
        type=float,
        default=DEFAULT_OUTLIER_MAX_BAR_RANGE_PCT,
        help="Reviewable intrabar (high-low)/open flag threshold (default: 0.20; never discards)",
    )
    parser.add_argument(
        "--calendar-file",
        type=Path,
        default=None,
        help="Optional JSON exchange calendar (holidays, known_trading_dates, special_sessions)",
    )
    parser.add_argument(
        "--historical-cas-eligibility-confirmed",
        action="store_true",
        help="Declare that historical CAS eligibility evidence is independently confirmed",
    )
    parser.add_argument(
        "--allow-unsigned-manifest",
        action="store_true",
        help="Explicitly permit a legacy Phase 1 manifest without a detached SHA-256 sidecar",
    )
    parser.add_argument(
        "--instrument-master-raw",
        type=Path,
        default=None,
        help="Optional BOD NSE.json.gz/JSON snapshot to verify (key, symbol, ISIN) before write",
    )
    parser.add_argument(
        "--expected-bod-sha256",
        default=None,
        help="Optional expected SHA-256 hex digest of --instrument-master-raw",
    )
    parser.add_argument(
        "--allow-quarantine",
        action="store_true",
        help="Return success when rows were quarantined (source conflicts still return exit 2)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and simulate idempotency/conflict counts without modifying DB or manifests",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Optional .env file path (only used for FUZZY_JOURNEY_DATA_DIR if --data-dir omitted)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    env_file: Path | None
    if args.env_file is not None:
        env_file = args.env_file
    else:
        default_env = Path(".env")
        env_file = default_env if (args.data_dir is None and default_env.is_file()) else None

    try:
        data_dir = _resolve_data_dir(
            args.data_dir,
            manifest_path=args.manifest,
            env_file=env_file,
        )
        db_path = (
            args.db_path
            if args.db_path is not None
            else (data_dir / "canonical" / "fuzzy_journey.sqlite3")
        )
        instruments = _load_instruments_master(args.instrument_master_raw)
        source = load_phase1_manifest(
            args.manifest,
            data_dir=data_dir,
            allow_unsigned_manifest=bool(args.allow_unsigned_manifest),
            instruments=instruments,
            expected_bod_master_sha256=args.expected_bod_sha256,
            bod_master_raw_path=args.instrument_master_raw,
        )
        calendar = _load_calendar(args.calendar_file)
        raw_bytes = resolve_and_verify_raw_artifact(source, data_dir=data_dir)
        batch = normalize_raw_artifact(
            source,
            raw_bytes,
            normalization_version=args.normalization_version,
            calendar=calendar,
            historical_cas_eligibility_confirmed=bool(args.historical_cas_eligibility_confirmed),
            outlier_max_bar_range_pct=args.outlier_max_range_pct,
        )
        commit_sha = _detect_source_commit_sha()
        with SQLiteCanonicalStore(db_path) as store:
            summary = store.ingest_batch(
                batch,
                dry_run=bool(args.dry_run),
                source_commit_sha=commit_sha,
            )

        manifest_rel_out: str | None = None
        if not args.dry_run:
            safe_key = _safe_slug(source.instrument_key)
            norm_slug = _safe_slug(batch.normalization_version)
            from_part = source.from_date or "na"
            to_part = source.to_date or "na"
            out_name = (
                f"canonical_{_safe_slug(source.provider)}_{safe_key}_"
                f"{source.interval}_{from_part}_{to_part}_nv{norm_slug}_{summary.run_id}.json"
            )
            out_path = data_dir / "manifests" / out_name
            out_path = write_manifest_artifact(out_path, summary.to_dict())
            manifest_rel_out = str(out_path.relative_to(data_dir))

        output = summary.to_dict()
        output["canonical_manifest_path"] = manifest_rel_out
        output["manifest_semantic_sha256"] = source.manifest_semantic_sha256
        output["manifest_digest_version"] = source.manifest_digest_version
        output["manifest_integrity_status"] = source.integrity_status
        print(json.dumps(output, indent=2, sort_keys=True))
        if summary.source_conflicts > 0:
            return 2
        if summary.quarantined > 0 and not args.allow_quarantine:
            return 1
        return 0
    except (ConfigurationError, RawArtifactVerificationError, CanonicalPipelineError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
