"""Idempotent daily incremental 5-minute ingestion engine for NIFTY 50 (equities + index).

Design guarantees:
- Determines the latest fully completed NSE trading session from the versioned
  composite calendar and current ``Asia/Kolkata`` time (default completion
  cutoff ``16:15 IST``, respecting special/Muhurat/DR split session close times).
- Applies point-in-time NIFTY 50 membership effective dates (never announcement dates).
- Uses strict 1-date request windows and catches up each active instrument in
  chronological order after its last verified date.
- Persists durable per-instrument/date state machine rows + append-only attempts
  in SQLite, protected by ``fcntl.flock`` process locking and recoverable stale
  ``RUNNING`` leases.
- Reconciles crash-after-raw-write artifacts by verified content SHA-256 without
  overwriting existing WORM raw bytes.
- ``dry_run=True`` and ``get_status()`` perform zero network calls and zero writes.
- Every live run writes an immutable run manifest JSON + detached ``.sha256`` sidecar.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import random
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from enum import StrEnum
from pathlib import Path
from types import TracebackType
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fuzzy_journey.config.settings import SecretValue, redact_secrets
from fuzzy_journey.data.canonical.nifty50_normalizer import normalize_raw_v2
from fuzzy_journey.data.ingestion.pipeline import (
    _content_addressed_path,
    compute_sha256,
    save_raw_bytes,
    write_manifest_artifact,
)
from fuzzy_journey.data.models import IndexInstrumentRecord, InstrumentRecord
from fuzzy_journey.data.providers.base import (
    AuthenticationError,
    PermissionDeniedError,
    ProviderContractError,
    RateLimitError,
    TransientProviderError,
)
from fuzzy_journey.data.providers.upstox import (
    UPSTOX_API_VERSION,
    UPSTOX_HISTORICAL_ENDPOINT_TEMPLATE,
    UPSTOX_PROVIDER_NAME,
    UpstoxProvider,
)
from fuzzy_journey.data.storage.nifty50_store import (
    INSTRUMENT_KIND_EQUITY,
    INSTRUMENT_KIND_INDEX,
    Nifty50CanonicalStore,
)
from fuzzy_journey.data.universes.nifty50 import Nifty50Registry
from fuzzy_journey.data.validation.candles import DEFAULT_EXCHANGE_TIMEZONE
from fuzzy_journey.data.validation.completeness import CalendarView

_IST = ZoneInfo(DEFAULT_EXCHANGE_TIMEZONE)
DEFAULT_CUTOFF_IST = dtime(16, 15)
DEFAULT_STALE_LEASE_SECONDS = 900.0
DAILY_RUN_MANIFEST_SCHEMA_VERSION = "1.0"
_SAFE_KEY_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")


class DailyStatus(StrEnum):
    """Durable state-machine values for one ``(instrument_kind, instrument_key, trading_date)``."""

    PLANNED = "PLANNED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    SUCCEEDED_NO_DATA = "SUCCEEDED_NO_DATA"
    FAILED_RETRYABLE = "FAILED_RETRYABLE"
    FAILED_PERMANENT = "FAILED_PERMANENT"
    NOT_A_SESSION = "NOT_A_SESSION"
    UNVERIFIED_CALENDAR = "UNVERIFIED_CALENDAR"
    AUTH_REQUIRED = "AUTH_REQUIRED"


_TERMINAL_OK_STATUSES = frozenset(
    {DailyStatus.SUCCEEDED.value, DailyStatus.SUCCEEDED_NO_DATA.value}
)


class DailyLockError(RuntimeError):
    """Raised when another daily ingestion process already holds the exclusive file lock."""


def _safe_slug(value: str) -> str:
    cleaned = "".join(ch if ch in _SAFE_KEY_CHARS else "_" for ch in value.strip()).strip("_")
    return cleaned or "item"


class ProcessFileLock:
    """Non-blocking advisory ``fcntl.flock`` lock preventing concurrent daily runs."""

    def __init__(self, lock_path: Path) -> None:
        self._lock_path = lock_path
        self._fd: Any | None = None

    def __enter__(self) -> ProcessFileLock:
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = self._lock_path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            fh.close()
            raise DailyLockError(
                f"Another daily ingestion process already holds {self._lock_path.name}."
            ) from exc
        fh.seek(0)
        fh.truncate()
        fh.write(f"acquired_at_utc={datetime.now(UTC).isoformat()}\n")
        fh.flush()
        self._fd = fh
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd.fileno(), fcntl.LOCK_UN)
            finally:
                self._fd.close()
                self._fd = None


@dataclass(frozen=True)
class DailyTarget:
    """One planned 1-date fetch unit for either the index or an active equity constituent."""

    instrument_kind: str  # "EQUITY" | "INDEX"
    instrument_key: str
    trading_symbol: str
    trading_date: date
    interval: str = "5m"
    action: str = "FETCH"  # "FETCH" | "SKIP_COMPLETED" | "UNVERIFIED_CALENDAR" | "UNAVAILABLE"
    reason: str = ""


@dataclass(frozen=True)
class DailyTargetOutcome:
    """Execution result for one ``DailyTarget`` (no secrets)."""

    instrument_kind: str
    instrument_key: str
    trading_symbol: str
    trading_date: str
    status: str
    raw_sha256: str | None
    raw_file_path: str | None
    manifest_file_path: str | None
    row_count: int
    accepted_inserted: int
    duplicate_unchanged: int
    quarantined: int
    source_conflicts: int
    reconciled_from_disk: bool = False
    error_type: str | None = None
    error_message: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "instrument_kind": self.instrument_kind,
            "instrument_key": self.instrument_key,
            "trading_symbol": self.trading_symbol,
            "trading_date": self.trading_date,
            "status": self.status,
            "raw_sha256": self.raw_sha256,
            "raw_file_path": self.raw_file_path,
            "manifest_file_path": self.manifest_file_path,
            "row_count": self.row_count,
            "accepted_inserted": self.accepted_inserted,
            "duplicate_unchanged": self.duplicate_unchanged,
            "quarantined": self.quarantined,
            "source_conflicts": self.source_conflicts,
            "reconciled_from_disk": self.reconciled_from_disk,
            "error_type": self.error_type,
            "error_message": self.error_message,
        }


@dataclass(frozen=True)
class DailyRunResult:
    """Structured summary emitted by dry-run or live daily incremental execution."""

    run_id: str
    mode: str  # "dry_run" | "live" | "no_session" | "auth_required"
    exit_code: int
    interval: str
    as_of_utc: str
    latest_completed_session: str | None
    target_dates: tuple[str, ...]
    planned_count: int
    fetched_succeeded: int
    fetched_no_data: int
    skipped_completed: int
    failed_retryable: int
    failed_permanent: int
    auth_required: int
    unverified_calendar: int
    reconciled_from_disk: int
    run_manifest_path: str | None
    outcomes: tuple[DailyTargetOutcome, ...]
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "mode": self.mode,
            "exit_code": self.exit_code,
            "interval": self.interval,
            "as_of_utc": self.as_of_utc,
            "latest_completed_session": self.latest_completed_session,
            "target_dates": list(self.target_dates),
            "planned_count": self.planned_count,
            "fetched_succeeded": self.fetched_succeeded,
            "fetched_no_data": self.fetched_no_data,
            "skipped_completed": self.skipped_completed,
            "failed_retryable": self.failed_retryable,
            "failed_permanent": self.failed_permanent,
            "auth_required": self.auth_required,
            "unverified_calendar": self.unverified_calendar,
            "reconciled_from_disk": self.reconciled_from_disk,
            "run_manifest_path": self.run_manifest_path,
            "notes": list(self.notes),
            "outcomes": [o.to_dict() for o in self.outcomes],
        }


def _session_completion_time_ist(
    cal: CalendarView, trading_date: date, default_cutoff: dtime
) -> dtime:
    """Return the completion cutoff in IST for one trading day (respecting special closes)."""
    day_info = cal.resolve_day(trading_date)
    if not day_info.is_trading_day:
        return default_cutoff
    if day_info.continuous_slots_ist or day_info.closing_auction_slots_ist:
        all_slots = (*day_info.continuous_slots_ist, *day_info.closing_auction_slots_ist)
        last_slot = max(all_slots)
        # Allow margin after last bar-start (incl. CAS); never earlier than default full close.
        end_dt = last_slot + timedelta(minutes=20)
        if day_info.day_type in {"muhurat_session", "shortened_session", "special_session"}:
            return end_dt.time()
    return default_cutoff


def determine_latest_completed_session(
    *,
    now_utc: datetime,
    calendar: CalendarView,
    cutoff_ist: dtime = DEFAULT_CUTOFF_IST,
    as_of_date: date | None = None,
    lookback_days: int = 31,
) -> tuple[date | None, str]:
    """Return ``(latest_completed_date, reason)`` strictly in ``Asia/Kolkata``.

    Never returns a forming/in-progress session or a weekend/holiday.
    When ``as_of_date`` is given, evaluates strictly up through ``as_of_date``
    (still rejecting ``as_of_date`` if ``as_of_date`` is today before cutoff or
    in the future relative to ``now_utc``).
    """
    if now_utc.tzinfo is None or now_utc.utcoffset() is None:
        raise ValueError("now_utc must be timezone-aware.")
    now_ist = now_utc.astimezone(_IST)
    today_ist = now_ist.date()
    candidate = min(as_of_date, today_ist) if as_of_date is not None else today_ist

    for offset in range(lookback_days + 1):
        day = candidate - timedelta(days=offset)
        day_info = calendar.resolve_day(day)
        if day_info.day_type == "pending_session" and not day_info.is_verified and day == candidate:
            continue
        if not day_info.is_trading_day:
            continue
        if day == today_ist:
            eff_cutoff = _session_completion_time_ist(calendar, day, cutoff_ist)
            if now_ist.time() < eff_cutoff:
                continue
        return day, (
            f"Completed session {day.isoformat()} "
            f"(day_type={day_info.day_type}, as_of_ist={now_ist.isoformat()})"
        )
    return None, f"No completed trading session found within {lookback_days} days of {candidate}."


_DAILY_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS daily_ingest_state (
    provider TEXT NOT NULL,
    instrument_kind TEXT NOT NULL CHECK (instrument_kind IN ('EQUITY', 'INDEX')),
    instrument_key TEXT NOT NULL,
    trading_symbol TEXT NOT NULL,
    interval TEXT NOT NULL CHECK (interval = '5m'),
    trading_date TEXT NOT NULL,
    status TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    last_attempt_at_utc TEXT,
    lease_owner TEXT,
    lease_started_at_utc TEXT,
    retrieved_at_utc TEXT,
    http_status INTEGER,
    raw_sha256 TEXT,
    raw_file_path TEXT,
    manifest_file_path TEXT,
    row_count INTEGER NOT NULL DEFAULT 0,
    completeness_outcome TEXT,
    error_type TEXT,
    error_message TEXT,
    prior_success_sha256 TEXT,
    prior_success_manifest_path TEXT,
    updated_at_utc TEXT NOT NULL,
    PRIMARY KEY (provider, instrument_kind, instrument_key, interval, trading_date)
);

CREATE TABLE IF NOT EXISTS daily_ingest_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    instrument_kind TEXT NOT NULL,
    instrument_key TEXT NOT NULL,
    interval TEXT NOT NULL,
    trading_date TEXT NOT NULL,
    attempt_number INTEGER NOT NULL,
    attempted_at_utc TEXT NOT NULL,
    outcome_status TEXT NOT NULL,
    http_status INTEGER,
    raw_sha256 TEXT,
    raw_file_path TEXT,
    manifest_file_path TEXT,
    error_type TEXT,
    error_message TEXT
);

CREATE TABLE IF NOT EXISTS daily_ingest_runs (
    run_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    started_at_utc TEXT NOT NULL,
    finished_at_utc TEXT,
    latest_completed_session TEXT,
    planned_count INTEGER NOT NULL,
    succeeded_count INTEGER NOT NULL,
    no_data_count INTEGER NOT NULL,
    skipped_count INTEGER NOT NULL,
    failed_count INTEGER NOT NULL,
    auth_required_count INTEGER NOT NULL,
    exit_code INTEGER NOT NULL,
    run_manifest_path TEXT
);
"""


class DailyStateStore:
    """Durable SQLite state machine for daily incremental ingestion (read-only safe)."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._conn: sqlite3.Connection | None = None

    def __enter__(self) -> DailyStateStore:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _connect_write(self) -> sqlite3.Connection:
        if self._conn is None:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self._db_path, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = FULL")
            conn.executescript(_DAILY_SCHEMA_SQL)
            self._conn = conn
        return self._conn

    def _connect_ro(self) -> sqlite3.Connection | None:
        if not self._db_path.is_file():
            return None
        uri = f"file:{quote(str(self._db_path.resolve()))}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def get_row_ro(
        self,
        *,
        provider: str,
        instrument_kind: str,
        instrument_key: str,
        interval: str,
        trading_date: date,
    ) -> dict[str, object] | None:
        conn = self._connect_ro()
        if conn is None:
            return None
        try:
            tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_ingest_state'"
            ).fetchone()
            if tbl is None:
                return None
            row = conn.execute(
                """
                SELECT * FROM daily_ingest_state
                WHERE provider=? AND instrument_kind=? AND instrument_key=?
                  AND interval=? AND trading_date=?
                """,
                (provider, instrument_kind, instrument_key, interval, trading_date.isoformat()),
            ).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def last_verified_date_ro(
        self,
        *,
        provider: str,
        instrument_kind: str,
        instrument_key: str,
        interval: str,
    ) -> date | None:
        conn = self._connect_ro()
        if conn is None:
            return None
        try:
            tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_ingest_state'"
            ).fetchone()
            if tbl is None:
                return None
            row = conn.execute(
                """
                SELECT MAX(trading_date) FROM daily_ingest_state
                WHERE provider=? AND instrument_kind=? AND instrument_key=?
                  AND interval=? AND status IN ('SUCCEEDED', 'SUCCEEDED_NO_DATA')
                """,
                (provider, instrument_kind, instrument_key, interval),
            ).fetchone()
            if row and row[0]:
                return date.fromisoformat(str(row[0]))
            return None
        finally:
            conn.close()

    def recover_stale_leases(self, *, now_utc: datetime, stale_lease_seconds: float) -> int:
        """Transition expired ``RUNNING`` rows back to ``FAILED_RETRYABLE`` for audit/retry."""
        if not self._db_path.is_file():
            return 0
        conn = self._connect_write()
        cutoff = now_utc.astimezone(UTC) - timedelta(seconds=stale_lease_seconds)
        recovered = 0
        conn.execute("BEGIN IMMEDIATE")
        try:
            rows = conn.execute(
                "SELECT provider, instrument_kind, instrument_key, interval, trading_date, "
                "lease_started_at_utc FROM daily_ingest_state WHERE status = 'RUNNING'"
            ).fetchall()
            for r in rows:
                started_raw = r["lease_started_at_utc"]
                if not started_raw:
                    expired = True
                else:
                    started = datetime.fromisoformat(str(started_raw).replace("Z", "+00:00"))
                    expired = started.astimezone(UTC) <= cutoff
                if expired:
                    conn.execute(
                        """
                        UPDATE daily_ingest_state
                        SET status='FAILED_RETRYABLE', lease_owner=NULL,
                            error_type='StaleLeaseRecovered',
                            error_message='Recovered stale RUNNING lease after interruption.',
                            updated_at_utc=?
                        WHERE provider=? AND instrument_kind=? AND instrument_key=?
                          AND interval=? AND trading_date=?
                        """,
                        (
                            now_utc.astimezone(UTC).isoformat(),
                            r["provider"],
                            r["instrument_kind"],
                            r["instrument_key"],
                            r["interval"],
                            r["trading_date"],
                        ),
                    )
                    recovered += 1
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        return recovered

    def mark_running(
        self,
        *,
        provider: str,
        target: DailyTarget,
        lease_owner: str,
        now_utc: datetime,
    ) -> int:
        conn = self._connect_write()
        ts = now_utc.astimezone(UTC).isoformat()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                """
                SELECT attempt_count FROM daily_ingest_state
                WHERE provider=? AND instrument_kind=? AND instrument_key=?
                  AND interval=? AND trading_date=?
                """,
                (
                    provider,
                    target.instrument_kind,
                    target.instrument_key,
                    target.interval,
                    target.trading_date.isoformat(),
                ),
            ).fetchone()
            attempt_no = (int(row["attempt_count"]) + 1) if row else 1
            if row is None:
                conn.execute(
                    """
                    INSERT INTO daily_ingest_state (
                        provider, instrument_kind, instrument_key, trading_symbol,
                        interval, trading_date, status, attempt_count,
                        last_attempt_at_utc, lease_owner, lease_started_at_utc, updated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, 'RUNNING', ?, ?, ?, ?, ?)
                    """,
                    (
                        provider,
                        target.instrument_kind,
                        target.instrument_key,
                        target.trading_symbol,
                        target.interval,
                        target.trading_date.isoformat(),
                        attempt_no,
                        ts,
                        lease_owner,
                        ts,
                        ts,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE daily_ingest_state
                    SET status='RUNNING', attempt_count=?, last_attempt_at_utc=?,
                        lease_owner=?, lease_started_at_utc=?, updated_at_utc=?
                    WHERE provider=? AND instrument_kind=? AND instrument_key=?
                      AND interval=? AND trading_date=?
                    """,
                    (
                        attempt_no,
                        ts,
                        lease_owner,
                        ts,
                        ts,
                        provider,
                        target.instrument_kind,
                        target.instrument_key,
                        target.interval,
                        target.trading_date.isoformat(),
                    ),
                )
            conn.execute("COMMIT")
            return attempt_no
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    def record_outcome(
        self,
        *,
        run_id: str,
        provider: str,
        target: DailyTarget,
        attempt_number: int,
        status: DailyStatus,
        now_utc: datetime,
        http_status: int | None = None,
        raw_sha256: str | None = None,
        raw_file_path: str | None = None,
        manifest_file_path: str | None = None,
        retrieved_at_utc: str | None = None,
        row_count: int = 0,
        completeness_outcome: str | None = None,
        error_type: str | None = None,
        error_message: str | None = None,
    ) -> None:
        conn = self._connect_write()
        ts = now_utc.astimezone(UTC).isoformat()
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                """
                SELECT status, raw_sha256, manifest_file_path, prior_success_sha256,
                       prior_success_manifest_path
                FROM daily_ingest_state
                WHERE provider=? AND instrument_kind=? AND instrument_key=?
                  AND interval=? AND trading_date=?
                """,
                (
                    provider,
                    target.instrument_kind,
                    target.instrument_key,
                    target.interval,
                    target.trading_date.isoformat(),
                ),
            ).fetchone()
            prior_sha = None
            prior_manifest = None
            if existing is not None:
                prior_sha = existing["prior_success_sha256"] or (
                    existing["raw_sha256"] if existing["status"] in _TERMINAL_OK_STATUSES else None
                )
                prior_manifest = existing["prior_success_manifest_path"] or (
                    existing["manifest_file_path"]
                    if existing["status"] in _TERMINAL_OK_STATUSES
                    else None
                )
            new_prior_sha: str | None
            new_prior_manifest: str | None
            if status.value in _TERMINAL_OK_STATUSES and raw_sha256 is not None:
                new_prior_sha = raw_sha256
                new_prior_manifest = manifest_file_path
            else:
                new_prior_sha = prior_sha
                new_prior_manifest = prior_manifest

            conn.execute(
                """
                INSERT INTO daily_ingest_state (
                    provider, instrument_kind, instrument_key, trading_symbol,
                    interval, trading_date, status, attempt_count,
                    last_attempt_at_utc, lease_owner, lease_started_at_utc,
                    retrieved_at_utc, http_status, raw_sha256, raw_file_path,
                    manifest_file_path, row_count, completeness_outcome,
                    error_type, error_message, prior_success_sha256,
                    prior_success_manifest_path, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(provider, instrument_kind, instrument_key, interval, trading_date)
                DO UPDATE SET
                    status=excluded.status,
                    attempt_count=excluded.attempt_count,
                    last_attempt_at_utc=excluded.last_attempt_at_utc,
                    lease_owner=NULL,
                    lease_started_at_utc=NULL,
                    retrieved_at_utc=COALESCE(
                        excluded.retrieved_at_utc, daily_ingest_state.retrieved_at_utc
                    ),
                    http_status=COALESCE(excluded.http_status, daily_ingest_state.http_status),
                    raw_sha256=COALESCE(excluded.raw_sha256, daily_ingest_state.raw_sha256),
                    raw_file_path=COALESCE(
                        excluded.raw_file_path, daily_ingest_state.raw_file_path
                    ),
                    manifest_file_path=COALESCE(
                        excluded.manifest_file_path, daily_ingest_state.manifest_file_path
                    ),
                    row_count=excluded.row_count,
                    completeness_outcome=excluded.completeness_outcome,
                    error_type=excluded.error_type,
                    error_message=excluded.error_message,
                    prior_success_sha256=excluded.prior_success_sha256,
                    prior_success_manifest_path=excluded.prior_success_manifest_path,
                    updated_at_utc=excluded.updated_at_utc
                """,
                (
                    provider,
                    target.instrument_kind,
                    target.instrument_key,
                    target.trading_symbol,
                    target.interval,
                    target.trading_date.isoformat(),
                    status.value,
                    attempt_number,
                    ts,
                    retrieved_at_utc,
                    http_status,
                    raw_sha256,
                    raw_file_path,
                    manifest_file_path,
                    row_count,
                    completeness_outcome,
                    error_type,
                    error_message,
                    new_prior_sha,
                    new_prior_manifest,
                    ts,
                ),
            )
            conn.execute(
                """
                INSERT INTO daily_ingest_attempts (
                    run_id, provider, instrument_kind, instrument_key, interval,
                    trading_date, attempt_number, attempted_at_utc, outcome_status,
                    http_status, raw_sha256, raw_file_path, manifest_file_path,
                    error_type, error_message
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    provider,
                    target.instrument_kind,
                    target.instrument_key,
                    target.interval,
                    target.trading_date.isoformat(),
                    attempt_number,
                    ts,
                    status.value,
                    http_status,
                    raw_sha256,
                    raw_file_path,
                    manifest_file_path,
                    error_type,
                    error_message,
                ),
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    def record_run(
        self, result: DailyRunResult, *, started_at_utc: str, finished_at_utc: str
    ) -> None:
        conn = self._connect_write()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO daily_ingest_runs (
                    run_id, mode, started_at_utc, finished_at_utc, latest_completed_session,
                    planned_count, succeeded_count, no_data_count, skipped_count,
                    failed_count, auth_required_count, exit_code, run_manifest_path
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    result.run_id,
                    result.mode,
                    started_at_utc,
                    finished_at_utc,
                    result.latest_completed_session,
                    result.planned_count,
                    result.fetched_succeeded,
                    result.fetched_no_data,
                    result.skipped_completed,
                    result.failed_retryable + result.failed_permanent,
                    result.auth_required,
                    result.exit_code,
                    result.run_manifest_path,
                ),
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    def get_status_ro(self) -> dict[str, object]:
        """Return strictly read-only status summary (never creates DB file)."""
        conn = self._connect_ro()
        if conn is None:
            return {
                "state_db_exists": False,
                "counts_by_status": {},
                "instruments": [],
                "recent_runs": [],
            }
        try:
            tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_ingest_state'"
            ).fetchone()
            if tbl is None:
                return {
                    "state_db_exists": True,
                    "counts_by_status": {},
                    "instruments": [],
                    "recent_runs": [],
                }
            counts = {
                str(r[0]): int(r[1])
                for r in conn.execute(
                    "SELECT status, COUNT(*) FROM daily_ingest_state GROUP BY status"
                )
            }
            inst_rows = conn.execute(
                """
                SELECT instrument_kind, instrument_key, trading_symbol,
                       MAX(
                           CASE WHEN status IN ('SUCCEEDED','SUCCEEDED_NO_DATA')
                                THEN trading_date END
                       ) AS last_complete_date,
                       SUM(
                           CASE WHEN status IN (
                               'FAILED_RETRYABLE', 'FAILED_PERMANENT', 'AUTH_REQUIRED'
                           )
                                THEN 1 ELSE 0 END
                       ) AS failed_dates,
                       SUM(CASE WHEN status = 'SUCCEEDED' THEN row_count ELSE 0 END) AS total_rows,
                       MAX(raw_sha256) AS latest_sha256
                FROM daily_ingest_state
                GROUP BY instrument_kind, instrument_key, trading_symbol
                ORDER BY instrument_kind, trading_symbol
                """
            ).fetchall()
            runs = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM daily_ingest_runs ORDER BY started_at_utc DESC LIMIT 10"
                )
            ]
            return {
                "state_db_exists": True,
                "counts_by_status": counts,
                "instruments": [dict(r) for r in inst_rows],
                "recent_runs": runs,
            }
        finally:
            conn.close()


def _iter_dates(start: date, end: date) -> list[date]:
    out: list[date] = []
    cur = start
    while cur <= end:
        out.append(cur)
        cur += timedelta(days=1)
    return out


def plan_daily_targets(
    *,
    registry: Nifty50Registry,
    calendar: CalendarView,
    state_store: DailyStateStore,
    latest_completed_session: date,
    start_date: date | None = None,
    refetch_date: date | None = None,
    provider_name: str = UPSTOX_PROVIDER_NAME,
    interval: str = "5m",
) -> tuple[DailyTarget, ...]:
    """Build deterministic chronological 1-date fetch targets without writing anything."""
    if refetch_date is not None:
        if refetch_date > latest_completed_session:
            raise ValueError(
                f"refetch_date ({refetch_date.isoformat()}) exceeds latest completed session "
                f"({latest_completed_session.isoformat()})."
            )
        target_days = [refetch_date]
    elif start_date is not None:
        target_days = _iter_dates(start_date, latest_completed_session)
    else:
        target_days = [latest_completed_session]

    targets: list[DailyTarget] = []
    for day in target_days:
        day_info = calendar.resolve_day(day)
        is_pending = day_info.day_type == "pending_session" and not day_info.is_verified
        if not day_info.is_trading_day and not is_pending:
            continue

        # 1. Index first
        idx_key = registry.index_definition.instrument_key
        idx_sym = registry.index_definition.trading_symbol
        if is_pending:
            targets.append(
                DailyTarget(
                    instrument_kind=INSTRUMENT_KIND_INDEX,
                    instrument_key=idx_key,
                    trading_symbol=idx_sym,
                    trading_date=day,
                    interval=interval,
                    action="UNVERIFIED_CALENDAR",
                    reason=day_info.reason,
                )
            )
        else:
            existing_idx = state_store.get_row_ro(
                provider=provider_name,
                instrument_kind=INSTRUMENT_KIND_INDEX,
                instrument_key=idx_key,
                interval=interval,
                trading_date=day,
            )
            if (
                refetch_date is None
                and existing_idx is not None
                and existing_idx["status"] in _TERMINAL_OK_STATUSES
            ):
                targets.append(
                    DailyTarget(
                        instrument_kind=INSTRUMENT_KIND_INDEX,
                        instrument_key=idx_key,
                        trading_symbol=idx_sym,
                        trading_date=day,
                        interval=interval,
                        action="SKIP_COMPLETED",
                        reason="Already succeeded in durable daily state.",
                    )
                )
            else:
                targets.append(
                    DailyTarget(
                        instrument_kind=INSTRUMENT_KIND_INDEX,
                        instrument_key=idx_key,
                        trading_symbol=idx_sym,
                        trading_date=day,
                        interval=interval,
                        action="FETCH",
                        reason="Scheduled index daily 5m bar fetch.",
                    )
                )

        # 2. Active NIFTY 50 equity constituents (using effective_from <= day < effective_to)
        if day < registry.coverage_start:
            continue
        query_day = min(day, registry.coverage_end)
        for member in registry.active_constituents_on(query_day):
            if member.provider_availability != "AVAILABLE_IN_BOD" or member.instrument_key is None:
                targets.append(
                    DailyTarget(
                        instrument_kind=INSTRUMENT_KIND_EQUITY,
                        instrument_key=member.security_id,
                        trading_symbol=member.trading_symbol,
                        trading_date=day,
                        interval=interval,
                        action="UNAVAILABLE",
                        reason=f"Provider availability: {member.provider_availability}",
                    )
                )
                continue
            if is_pending:
                targets.append(
                    DailyTarget(
                        instrument_kind=INSTRUMENT_KIND_EQUITY,
                        instrument_key=member.instrument_key,
                        trading_symbol=member.trading_symbol,
                        trading_date=day,
                        interval=interval,
                        action="UNVERIFIED_CALENDAR",
                        reason=day_info.reason,
                    )
                )
                continue
            existing_eq = state_store.get_row_ro(
                provider=provider_name,
                instrument_kind=INSTRUMENT_KIND_EQUITY,
                instrument_key=member.instrument_key,
                interval=interval,
                trading_date=day,
            )
            if (
                refetch_date is None
                and existing_eq is not None
                and existing_eq["status"] in _TERMINAL_OK_STATUSES
            ):
                targets.append(
                    DailyTarget(
                        instrument_kind=INSTRUMENT_KIND_EQUITY,
                        instrument_key=member.instrument_key,
                        trading_symbol=member.trading_symbol,
                        trading_date=day,
                        interval=interval,
                        action="SKIP_COMPLETED",
                        reason="Already succeeded in durable daily state.",
                    )
                )
            else:
                targets.append(
                    DailyTarget(
                        instrument_kind=INSTRUMENT_KIND_EQUITY,
                        instrument_key=member.instrument_key,
                        trading_symbol=member.trading_symbol,
                        trading_date=day,
                        interval=interval,
                        action="FETCH",
                        reason="Active NIFTY 50 constituent on effective date.",
                    )
                )

    return tuple(targets)


def _find_reconcilable_raw_artifact(
    *,
    output_dir: Path,
    provider_name: str,
    target: DailyTarget,
) -> tuple[Path, Path, str] | None:
    """Reconcile crash-after-raw-write artifact by matching filename & verified SHA-256."""
    safe_key = _safe_slug(target.instrument_key)
    day_s = target.trading_date.isoformat()
    base_name = f"daily_{provider_name}_{safe_key}_{target.interval}_{day_s}"
    manifest_path = output_dir / "manifests" / "daily" / f"{base_name}.json"
    sidecar_path = manifest_path.with_suffix(manifest_path.suffix + ".sha256")
    if not manifest_path.is_file() or not sidecar_path.is_file():
        return None
    try:
        manifest_bytes = manifest_path.read_bytes()
        expected_msha = sidecar_path.read_text(encoding="ascii").strip().lower()
        if hashlib.sha256(manifest_bytes).hexdigest() != expected_msha:
            return None
        meta = json.loads(manifest_bytes.decode("utf-8"))
        raw_rel = str(meta["raw_file_path"])
        raw_sha = str(meta["sha256"]).lower()
        raw_path = output_dir / raw_rel
        if not raw_path.is_file():
            return None
        if hashlib.sha256(raw_path.read_bytes()).hexdigest() != raw_sha:
            return None
        return raw_path, manifest_path, raw_sha
    except (OSError, ValueError, KeyError, json.JSONDecodeError):
        return None


def _compute_run_id(as_of_utc: str, target_dates: Sequence[str], mode: str) -> str:
    payload = f"{mode}|{as_of_utc}|{','.join(target_dates)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20]


def run_daily_ingest(
    *,
    provider: UpstoxProvider | None,
    registry: Nifty50Registry,
    calendar: CalendarView,
    output_dir: Path,
    state_store: DailyStateStore,
    canonical_store: Nifty50CanonicalStore | None,
    now_utc: datetime,
    cutoff_ist: dtime = DEFAULT_CUTOFF_IST,
    as_of_date: date | None = None,
    start_date: date | None = None,
    refetch_date: date | None = None,
    dry_run: bool = False,
    equity_instruments: Sequence[InstrumentRecord] | None = None,
    index_instruments: Sequence[IndexInstrumentRecord] | None = None,
    secrets_to_redact: Sequence[SecretValue] = (),
    source_commit_sha: str | None = None,
    stale_lease_seconds: float = DEFAULT_STALE_LEASE_SECONDS,
    max_target_retries: int = 2,
    backoff_base_seconds: float = 0.5,
    sleep_fn: Callable[[float], None] = time.sleep,
    jitter_fn: Callable[[], float] = random.random,
    allow_disk_reconcile: bool = True,
) -> DailyRunResult:
    """Execute or dry-run one idempotent daily incremental 5m ingestion cycle."""
    as_of_iso = now_utc.astimezone(UTC).isoformat()
    latest, session_reason = determine_latest_completed_session(
        now_utc=now_utc,
        calendar=calendar,
        cutoff_ist=cutoff_ist,
        as_of_date=as_of_date,
    )
    if latest is None:
        run_id = _compute_run_id(as_of_iso, (), "no_session")
        return DailyRunResult(
            run_id=run_id,
            mode="no_session",
            exit_code=0,
            interval="5m",
            as_of_utc=as_of_iso,
            latest_completed_session=None,
            target_dates=(),
            planned_count=0,
            fetched_succeeded=0,
            fetched_no_data=0,
            skipped_completed=0,
            failed_retryable=0,
            failed_permanent=0,
            auth_required=0,
            unverified_calendar=0,
            reconciled_from_disk=0,
            run_manifest_path=None,
            outcomes=(),
            notes=(session_reason,),
        )

    # Check if as_of_date itself is a weekend/holiday with zero catch-up dates requested.
    if as_of_date is not None and start_date is None and refetch_date is None:
        as_of_info = calendar.resolve_day(as_of_date)
        if not as_of_info.is_trading_day and as_of_info.day_type != "pending_session":
            # Still report NO_SESSION clearly while noting latest completed prior session.
            run_id = _compute_run_id(as_of_iso, (as_of_date.isoformat(),), "no_session")
            return DailyRunResult(
                run_id=run_id,
                mode="no_session",
                exit_code=0,
                interval="5m",
                as_of_utc=as_of_iso,
                latest_completed_session=latest.isoformat(),
                target_dates=(),
                planned_count=0,
                fetched_succeeded=0,
                fetched_no_data=0,
                skipped_completed=0,
                failed_retryable=0,
                failed_permanent=0,
                auth_required=0,
                unverified_calendar=0,
                reconciled_from_disk=0,
                run_manifest_path=None,
                outcomes=(),
                notes=(
                    f"{as_of_date.isoformat()} is NOT_A_SESSION ({as_of_info.reason}). "
                    f"Latest completed session: {latest.isoformat()}.",
                ),
            )

    # Per-instrument chronological catch-up when neither start_date nor refetch_date is passed.
    effective_start = start_date
    if effective_start is None and refetch_date is None:
        candidate_starts: list[date] = []
        last_idx = state_store.last_verified_date_ro(
            provider=UPSTOX_PROVIDER_NAME,
            instrument_kind=INSTRUMENT_KIND_INDEX,
            instrument_key=registry.index_definition.instrument_key,
            interval="5m",
        )
        if last_idx is not None and last_idx < latest:
            candidate_starts.append(last_idx + timedelta(days=1))
        # Also detect any active equity lagging behind latest completed session.
        query_day = min(latest, registry.coverage_end)
        if query_day >= registry.coverage_start:
            for member in registry.active_constituents_on(query_day):
                if (
                    member.instrument_key is None
                    or member.provider_availability != "AVAILABLE_IN_BOD"
                ):
                    continue
                last_eq = state_store.last_verified_date_ro(
                    provider=UPSTOX_PROVIDER_NAME,
                    instrument_kind=INSTRUMENT_KIND_EQUITY,
                    instrument_key=member.instrument_key,
                    interval="5m",
                )
                if last_eq is not None and last_eq < latest:
                    candidate_starts.append(max(member.effective_from, last_eq + timedelta(days=1)))
        if candidate_starts:
            effective_start = min(candidate_starts)

    targets = plan_daily_targets(
        registry=registry,
        calendar=calendar,
        state_store=state_store,
        latest_completed_session=latest,
        start_date=effective_start,
        refetch_date=refetch_date,
    )
    target_dates = tuple(sorted({t.trading_date.isoformat() for t in targets}))
    run_id = _compute_run_id(as_of_iso, target_dates, "dry_run" if dry_run else "live")

    if dry_run:
        outcomes = tuple(
            DailyTargetOutcome(
                instrument_kind=t.instrument_kind,
                instrument_key=t.instrument_key,
                trading_symbol=t.trading_symbol,
                trading_date=t.trading_date.isoformat(),
                status=(
                    DailyStatus.PLANNED.value
                    if t.action == "FETCH"
                    else (
                        DailyStatus.SUCCEEDED.value
                        if t.action == "SKIP_COMPLETED"
                        else (
                            DailyStatus.UNVERIFIED_CALENDAR.value
                            if t.action == "UNVERIFIED_CALENDAR"
                            else DailyStatus.FAILED_PERMANENT.value
                        )
                    )
                ),
                raw_sha256=None,
                raw_file_path=None,
                manifest_file_path=None,
                row_count=0,
                accepted_inserted=0,
                duplicate_unchanged=0,
                quarantined=0,
                source_conflicts=0,
                error_message=t.reason
                if t.action in {"UNAVAILABLE", "UNVERIFIED_CALENDAR"}
                else None,
            )
            for t in targets
        )
        return DailyRunResult(
            run_id=run_id,
            mode="dry_run",
            exit_code=0,
            interval="5m",
            as_of_utc=as_of_iso,
            latest_completed_session=latest.isoformat(),
            target_dates=target_dates,
            planned_count=len(targets),
            fetched_succeeded=0,
            fetched_no_data=0,
            skipped_completed=sum(1 for t in targets if t.action == "SKIP_COMPLETED"),
            failed_retryable=0,
            failed_permanent=sum(1 for t in targets if t.action == "UNAVAILABLE"),
            auth_required=0,
            unverified_calendar=sum(1 for t in targets if t.action == "UNVERIFIED_CALENDAR"),
            reconciled_from_disk=0,
            run_manifest_path=None,
            outcomes=outcomes,
            notes=(session_reason,),
        )

    lock_path = output_dir / "canonical" / ".daily_ingest.lock"
    with ProcessFileLock(lock_path):
        recovered = state_store.recover_stale_leases(
            now_utc=now_utc, stale_lease_seconds=stale_lease_seconds
        )
        notes: list[str] = [session_reason]
        if recovered:
            notes.append(f"Recovered {recovered} stale RUNNING lease(s).")

        if canonical_store is not None:
            canonical_store.load_membership_registry(registry, loaded_at_utc=as_of_iso)

        outcomes_list: list[DailyTargetOutcome] = []
        succeeded = 0
        no_data = 0
        skipped = 0
        failed_retryable = 0
        failed_permanent = 0
        auth_req = 0
        unverified_cal = 0
        reconciled_count = 0
        auth_halted = False
        lease_owner = f"run:{run_id}"

        for target in targets:
            if target.action == "SKIP_COMPLETED":
                skipped += 1
                outcomes_list.append(
                    DailyTargetOutcome(
                        instrument_kind=target.instrument_kind,
                        instrument_key=target.instrument_key,
                        trading_symbol=target.trading_symbol,
                        trading_date=target.trading_date.isoformat(),
                        status=DailyStatus.SUCCEEDED.value,
                        raw_sha256=None,
                        raw_file_path=None,
                        manifest_file_path=None,
                        row_count=0,
                        accepted_inserted=0,
                        duplicate_unchanged=0,
                        quarantined=0,
                        source_conflicts=0,
                    )
                )
                continue

            if target.action == "UNVERIFIED_CALENDAR":
                unverified_cal += 1
                attempt_no = state_store.mark_running(
                    provider=UPSTOX_PROVIDER_NAME,
                    target=target,
                    lease_owner=lease_owner,
                    now_utc=now_utc,
                )
                state_store.record_outcome(
                    run_id=run_id,
                    provider=UPSTOX_PROVIDER_NAME,
                    target=target,
                    attempt_number=attempt_no,
                    status=DailyStatus.UNVERIFIED_CALENDAR,
                    now_utc=now_utc,
                    error_type="UnverifiedCalendar",
                    error_message=target.reason,
                )
                outcomes_list.append(
                    DailyTargetOutcome(
                        instrument_kind=target.instrument_kind,
                        instrument_key=target.instrument_key,
                        trading_symbol=target.trading_symbol,
                        trading_date=target.trading_date.isoformat(),
                        status=DailyStatus.UNVERIFIED_CALENDAR.value,
                        raw_sha256=None,
                        raw_file_path=None,
                        manifest_file_path=None,
                        row_count=0,
                        accepted_inserted=0,
                        duplicate_unchanged=0,
                        quarantined=0,
                        source_conflicts=0,
                        error_type="UnverifiedCalendar",
                        error_message=target.reason,
                    )
                )
                continue

            if target.action == "UNAVAILABLE":
                failed_permanent += 1
                attempt_no = state_store.mark_running(
                    provider=UPSTOX_PROVIDER_NAME,
                    target=target,
                    lease_owner=lease_owner,
                    now_utc=now_utc,
                )
                state_store.record_outcome(
                    run_id=run_id,
                    provider=UPSTOX_PROVIDER_NAME,
                    target=target,
                    attempt_number=attempt_no,
                    status=DailyStatus.FAILED_PERMANENT,
                    now_utc=now_utc,
                    error_type="InstrumentUnavailable",
                    error_message=target.reason,
                )
                outcomes_list.append(
                    DailyTargetOutcome(
                        instrument_kind=target.instrument_kind,
                        instrument_key=target.instrument_key,
                        trading_symbol=target.trading_symbol,
                        trading_date=target.trading_date.isoformat(),
                        status=DailyStatus.FAILED_PERMANENT.value,
                        raw_sha256=None,
                        raw_file_path=None,
                        manifest_file_path=None,
                        row_count=0,
                        accepted_inserted=0,
                        duplicate_unchanged=0,
                        quarantined=0,
                        source_conflicts=0,
                        error_type="InstrumentUnavailable",
                        error_message=target.reason,
                    )
                )
                continue

            if auth_halted or provider is None:
                auth_req += 1
                attempt_no = state_store.mark_running(
                    provider=UPSTOX_PROVIDER_NAME,
                    target=target,
                    lease_owner=lease_owner,
                    now_utc=now_utc,
                )
                msg = "Authentication required (global halt on prior 401/403 or missing token)."
                state_store.record_outcome(
                    run_id=run_id,
                    provider=UPSTOX_PROVIDER_NAME,
                    target=target,
                    attempt_number=attempt_no,
                    status=DailyStatus.AUTH_REQUIRED,
                    now_utc=now_utc,
                    error_type="AuthenticationError",
                    error_message=msg,
                )
                outcomes_list.append(
                    DailyTargetOutcome(
                        instrument_kind=target.instrument_kind,
                        instrument_key=target.instrument_key,
                        trading_symbol=target.trading_symbol,
                        trading_date=target.trading_date.isoformat(),
                        status=DailyStatus.AUTH_REQUIRED.value,
                        raw_sha256=None,
                        raw_file_path=None,
                        manifest_file_path=None,
                        row_count=0,
                        accepted_inserted=0,
                        duplicate_unchanged=0,
                        quarantined=0,
                        source_conflicts=0,
                        error_type="AuthenticationError",
                        error_message=msg,
                    )
                )
                auth_halted = True
                continue

            attempt_no = state_store.mark_running(
                provider=UPSTOX_PROVIDER_NAME,
                target=target,
                lease_owner=lease_owner,
                now_utc=now_utc,
            )

            # Crash-after-raw-write recovery before issuing a fresh provider request.
            reconciled = (
                _find_reconcilable_raw_artifact(
                    output_dir=output_dir,
                    provider_name=UPSTOX_PROVIDER_NAME,
                    target=target,
                )
                if allow_disk_reconcile and refetch_date is None
                else None
            )
            raw_body: bytes
            raw_path: Path
            manifest_path: Path
            raw_sha: str
            http_status: int | None
            retrieved_at_utc: str
            was_reconciled = False

            if reconciled is not None:
                raw_path, manifest_path, raw_sha = reconciled
                raw_body = raw_path.read_bytes()
                meta = json.loads(manifest_path.read_text(encoding="utf-8"))
                http_status = int(meta.get("http_status", 200))
                retrieved_at_utc = str(meta.get("retrieved_at_utc", as_of_iso))
                was_reconciled = True
                reconciled_count += 1
            else:
                fetch_ok = False
                for retry_idx in range(max_target_retries + 1):
                    try:
                        if target.instrument_kind == INSTRUMENT_KIND_INDEX:
                            idx_res = provider.get_index_historical_candles(
                                instrument_key=target.instrument_key,
                                interval=target.interval,
                                from_date=target.trading_date,
                                to_date=target.trading_date,
                                indices=index_instruments,
                            )
                            raw_body = idx_res.raw_body
                            http_status = idx_res.http_status
                            retrieved_at_utc = idx_res.retrieved_at_utc
                        else:
                            eq_res = provider.get_historical_candles(
                                instrument_key=target.instrument_key,
                                interval=target.interval,
                                from_date=target.trading_date,
                                to_date=target.trading_date,
                                instruments=equity_instruments,
                            )
                            raw_body = eq_res.raw_body
                            http_status = eq_res.http_status
                            retrieved_at_utc = eq_res.retrieved_at_utc
                        fetch_ok = True
                        break
                    except (AuthenticationError, PermissionDeniedError) as exc:
                        safe_msg = redact_secrets(str(exc), secrets_to_redact)
                        state_store.record_outcome(
                            run_id=run_id,
                            provider=UPSTOX_PROVIDER_NAME,
                            target=target,
                            attempt_number=attempt_no,
                            status=DailyStatus.AUTH_REQUIRED,
                            now_utc=now_utc,
                            error_type=type(exc).__name__,
                            error_message=safe_msg,
                        )
                        auth_req += 1
                        auth_halted = True
                        outcomes_list.append(
                            DailyTargetOutcome(
                                instrument_kind=target.instrument_kind,
                                instrument_key=target.instrument_key,
                                trading_symbol=target.trading_symbol,
                                trading_date=target.trading_date.isoformat(),
                                status=DailyStatus.AUTH_REQUIRED.value,
                                raw_sha256=None,
                                raw_file_path=None,
                                manifest_file_path=None,
                                row_count=0,
                                accepted_inserted=0,
                                duplicate_unchanged=0,
                                quarantined=0,
                                source_conflicts=0,
                                error_type=type(exc).__name__,
                                error_message=safe_msg,
                            )
                        )
                        break
                    except ProviderContractError as exc:
                        safe_msg = redact_secrets(str(exc), secrets_to_redact)
                        state_store.record_outcome(
                            run_id=run_id,
                            provider=UPSTOX_PROVIDER_NAME,
                            target=target,
                            attempt_number=attempt_no,
                            status=DailyStatus.FAILED_PERMANENT,
                            now_utc=now_utc,
                            error_type=type(exc).__name__,
                            error_message=safe_msg,
                        )
                        failed_permanent += 1
                        outcomes_list.append(
                            DailyTargetOutcome(
                                instrument_kind=target.instrument_kind,
                                instrument_key=target.instrument_key,
                                trading_symbol=target.trading_symbol,
                                trading_date=target.trading_date.isoformat(),
                                status=DailyStatus.FAILED_PERMANENT.value,
                                raw_sha256=None,
                                raw_file_path=None,
                                manifest_file_path=None,
                                row_count=0,
                                accepted_inserted=0,
                                duplicate_unchanged=0,
                                quarantined=0,
                                source_conflicts=0,
                                error_type=type(exc).__name__,
                                error_message=safe_msg,
                            )
                        )
                        break
                    except (RateLimitError, TransientProviderError) as exc:
                        if retry_idx < max_target_retries:
                            delay = backoff_base_seconds * (2**retry_idx) * (0.5 + jitter_fn())
                            sleep_fn(delay)
                            continue
                        safe_msg = redact_secrets(str(exc), secrets_to_redact)
                        state_store.record_outcome(
                            run_id=run_id,
                            provider=UPSTOX_PROVIDER_NAME,
                            target=target,
                            attempt_number=attempt_no,
                            status=DailyStatus.FAILED_RETRYABLE,
                            now_utc=now_utc,
                            error_type=type(exc).__name__,
                            error_message=safe_msg,
                        )
                        failed_retryable += 1
                        outcomes_list.append(
                            DailyTargetOutcome(
                                instrument_kind=target.instrument_kind,
                                instrument_key=target.instrument_key,
                                trading_symbol=target.trading_symbol,
                                trading_date=target.trading_date.isoformat(),
                                status=DailyStatus.FAILED_RETRYABLE.value,
                                raw_sha256=None,
                                raw_file_path=None,
                                manifest_file_path=None,
                                row_count=0,
                                accepted_inserted=0,
                                duplicate_unchanged=0,
                                quarantined=0,
                                source_conflicts=0,
                                error_type=type(exc).__name__,
                                error_message=safe_msg,
                            )
                        )
                if not fetch_ok:
                    continue

                safe_key = _safe_slug(target.instrument_key)
                day_s = target.trading_date.isoformat()
                raw_rel = (
                    Path("raw")
                    / UPSTOX_PROVIDER_NAME
                    / "daily"
                    / f"{safe_key}_{target.interval}_{day_s}.json"
                )
                raw_path = _content_addressed_path(output_dir / raw_rel, raw_body)
                raw_sha = save_raw_bytes(raw_path, raw_body)
                base_name = f"daily_{UPSTOX_PROVIDER_NAME}_{safe_key}_{target.interval}_{day_s}"
                manifest_payload: dict[str, object] = {
                    "schema_version": "1.0",
                    "provider": UPSTOX_PROVIDER_NAME,
                    "api_version": UPSTOX_API_VERSION,
                    "endpoint_identifier": UPSTOX_HISTORICAL_ENDPOINT_TEMPLATE,
                    "instrument_kind": target.instrument_kind,
                    "instrument_key": target.instrument_key,
                    "symbol": target.trading_symbol,
                    "interval": target.interval,
                    "from_date": day_s,
                    "to_date": day_s,
                    "http_status": http_status,
                    "retrieved_at_utc": retrieved_at_utc,
                    "raw_file_path": str(raw_path.relative_to(output_dir)),
                    "sha256": raw_sha,
                    "universe_registry_version": registry.registry_version,
                    "universe_registry_sha256": registry.registry_sha256,
                    "source_commit_sha": source_commit_sha,
                }
                manifest_path = write_manifest_artifact(
                    output_dir / "manifests" / "daily" / f"{base_name}.json",
                    manifest_payload,
                )

            norm = normalize_raw_v2(
                raw_body,
                instrument_kind=target.instrument_kind,
                instrument_key=target.instrument_key,
                trading_symbol=target.trading_symbol,
                provider=UPSTOX_PROVIDER_NAME,
                interval=target.interval,
                from_date=target.trading_date,
                to_date=target.trading_date,
                ingested_at_utc=as_of_iso,
                calendar=calendar,
                expected_raw_sha256=raw_sha,
            )
            raw_rel_s = str(raw_path.relative_to(output_dir))
            man_rel_s = str(manifest_path.relative_to(output_dir))
            ins_cnt = dup_cnt = quar_cnt = conf_cnt = 0
            if canonical_store is not None:
                counts = canonical_store.ingest_candles(
                    run_id=f"{run_id}:{_safe_slug(target.instrument_key)}:{target.trading_date.isoformat()}",
                    candles=norm.accepted,
                    quarantine_records=norm.quarantine,
                    raw_payload_by_index=norm.raw_payload_by_index,
                    instrument_kind=target.instrument_kind,
                    provider=UPSTOX_PROVIDER_NAME,
                    instrument_key=target.instrument_key,
                    trading_symbol=target.trading_symbol,
                    interval=target.interval,
                    from_date=target.trading_date.isoformat(),
                    to_date=target.trading_date.isoformat(),
                    raw_file_path=raw_rel_s,
                    manifest_file_path=man_rel_s,
                    source_raw_sha256=raw_sha,
                    retrieved_at_utc=retrieved_at_utc,
                    ingested_at_utc=as_of_iso,
                    total_input_records=norm.total_input_records,
                )
                ins_cnt = counts.accepted_inserted
                dup_cnt = counts.duplicate_unchanged
                quar_cnt = counts.quarantined
                conf_cnt = counts.source_conflicts
            else:
                ins_cnt = len(norm.accepted)
                quar_cnt = len(norm.quarantine)

            final_status = (
                DailyStatus.SUCCEEDED_NO_DATA
                if norm.total_input_records == 0
                else DailyStatus.SUCCEEDED
            )
            if final_status == DailyStatus.SUCCEEDED_NO_DATA:
                no_data += 1
            else:
                succeeded += 1

            state_store.record_outcome(
                run_id=run_id,
                provider=UPSTOX_PROVIDER_NAME,
                target=target,
                attempt_number=attempt_no,
                status=final_status,
                now_utc=now_utc,
                http_status=http_status,
                raw_sha256=raw_sha,
                raw_file_path=raw_rel_s,
                manifest_file_path=man_rel_s,
                retrieved_at_utc=retrieved_at_utc,
                row_count=norm.total_input_records,
                completeness_outcome=(
                    "NO_DATA"
                    if norm.total_input_records == 0
                    else ("WITH_QUARANTINE" if (quar_cnt or conf_cnt) else "OK")
                ),
            )
            outcomes_list.append(
                DailyTargetOutcome(
                    instrument_kind=target.instrument_kind,
                    instrument_key=target.instrument_key,
                    trading_symbol=target.trading_symbol,
                    trading_date=target.trading_date.isoformat(),
                    status=final_status.value,
                    raw_sha256=raw_sha,
                    raw_file_path=raw_rel_s,
                    manifest_file_path=man_rel_s,
                    row_count=norm.total_input_records,
                    accepted_inserted=ins_cnt,
                    duplicate_unchanged=dup_cnt,
                    quarantined=quar_cnt,
                    source_conflicts=conf_cnt,
                    reconciled_from_disk=was_reconciled,
                )
            )

        exit_code = 0 if (failed_retryable == 0 and failed_permanent == 0 and auth_req == 0) else 1
        mode_label = "auth_required" if auth_halted else "live"
        run_manifest_payload: dict[str, object] = {
            "schema_version": DAILY_RUN_MANIFEST_SCHEMA_VERSION,
            "run_id": run_id,
            "mode": mode_label,
            "code_commit_sha": source_commit_sha,
            "universe_registry_id": registry.registry_id,
            "universe_registry_version": registry.registry_version,
            "universe_registry_sha256": registry.registry_sha256,
            "calendar_version": calendar.calendar_version,
            "calendar_snapshot_id": calendar.snapshot_id,
            "interval": "5m",
            "as_of_utc": as_of_iso,
            "latest_completed_session": latest.isoformat(),
            "target_dates": list(target_dates),
            "counts": {
                "planned": len(targets),
                "fetched_succeeded": succeeded,
                "fetched_no_data": no_data,
                "skipped_completed": skipped,
                "failed_retryable": failed_retryable,
                "failed_permanent": failed_permanent,
                "auth_required": auth_req,
                "unverified_calendar": unverified_cal,
                "reconciled_from_disk": reconciled_count,
            },
            "notes": notes,
            "outcomes": [o.to_dict() for o in outcomes_list],
        }
        run_manifest_path = write_manifest_artifact(
            output_dir / "manifests" / "daily_runs" / f"daily_run_{run_id}.json",
            run_manifest_payload,
        )
        run_rel = str(run_manifest_path.relative_to(output_dir))
        result = DailyRunResult(
            run_id=run_id,
            mode=mode_label,
            exit_code=exit_code,
            interval="5m",
            as_of_utc=as_of_iso,
            latest_completed_session=latest.isoformat(),
            target_dates=target_dates,
            planned_count=len(targets),
            fetched_succeeded=succeeded,
            fetched_no_data=no_data,
            skipped_completed=skipped,
            failed_retryable=failed_retryable,
            failed_permanent=failed_permanent,
            auth_required=auth_req,
            unverified_calendar=unverified_cal,
            reconciled_from_disk=reconciled_count,
            run_manifest_path=run_rel,
            outcomes=tuple(outcomes_list),
            notes=tuple(notes),
        )
        state_store.record_run(
            result, started_at_utc=as_of_iso, finished_at_utc=datetime.now(UTC).isoformat()
        )
        return result


def compute_canonical_db_digest_hint(raw_bytes: bytes) -> str:
    """Return lowercase SHA-256 hex digest (convenience wrapper)."""
    return compute_sha256(raw_bytes)
