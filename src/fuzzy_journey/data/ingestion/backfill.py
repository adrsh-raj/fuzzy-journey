"""Chunked, resumable, idempotent historical 5-minute backfill runner.

Builds directly on the existing Phase 1 immutable WORM artifact pipeline
(content-addressed raw bytes, atomic publication, SHA-256 manifest + sidecar)
and adds:
- Provider-compliant request chunking (strictly < 1 calendar month for 5m data,
  respecting Upstox's January 2022 floor and configurable smaller chunk limits).
- Conservative, deterministic client-side rate limiting with injectable clock/sleep.
- Durable SQLite acquisition-state journal (separate from ``canonical_candles`` so
  resuming an interrupted run skips completed chunks and preserves every attempt).
- Explicit repeated-delivery classification:
  ``INITIAL_DELIVERY``, ``IDENTICAL_DELIVERY``, or ``CHANGED_DELIVERY``.
- Immediate halt on permanent errors (auth/permission/contract) and resumable
  state recording on retryable failures (rate limits / 5xx / transport errors).
- Zero logging of tokens, Authorization headers, or secret values.
"""

from __future__ import annotations

import calendar
import sqlite3
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from types import TracebackType

from fuzzy_journey.data.ingestion.pipeline import (
    fetch_and_persist_sample_history,
)
from fuzzy_journey.data.models import InstrumentRecord
from fuzzy_journey.data.providers.base import (
    AuthenticationError,
    MarketDataProvider,
    PermissionDeniedError,
    ProviderContractError,
    RateLimitError,
    TransientProviderError,
)
from fuzzy_journey.data.providers.upstox import UPSTOX_MIN_MINUTE_HISTORY_DATE
from fuzzy_journey.data.validation.candles import ExchangeCalendar


class ChunkStatus(StrEnum):
    """Durable acquisition state for one logical historical backfill chunk."""

    PENDING = "PENDING"
    SUCCEEDED = "SUCCEEDED"
    SUCCEEDED_NO_DATA = "SUCCEEDED_NO_DATA"
    FAILED_RETRYABLE = "FAILED_RETRYABLE"
    FAILED_PERMANENT = "FAILED_PERMANENT"


class DeliveryClassification(StrEnum):
    """Outcome comparing a persisted raw payload against prior chunk deliveries."""

    INITIAL_DELIVERY = "INITIAL_DELIVERY"
    IDENTICAL_DELIVERY = "IDENTICAL_DELIVERY"
    CHANGED_DELIVERY = "CHANGED_DELIVERY"


@dataclass(frozen=True)
class BackfillChunk:
    """One inclusive, provider-compliant date range for a single API request."""

    from_date: date
    to_date: date

    def __post_init__(self) -> None:
        if self.to_date < self.from_date:
            raise ValueError("BackfillChunk.to_date cannot precede from_date.")


@dataclass(frozen=True)
class BackfillChunkRecord:
    """Persisted state of one logical chunk in the durable backfill journal."""

    provider: str
    instrument_key: str
    interval: str
    from_date: str
    to_date: str
    status: str
    attempt_count: int
    delivery_classification: str | None
    last_http_status: int | None
    last_raw_sha256: str | None
    last_raw_file_path: str | None
    last_manifest_file_path: str | None
    last_error_type: str | None
    last_error_message: str | None
    last_retrieved_at_utc: str | None
    updated_at_utc: str

    def to_dict(self) -> dict[str, object]:
        """Serialize to a JSON-compatible dictionary."""
        return {
            "provider": self.provider,
            "instrument_key": self.instrument_key,
            "interval": self.interval,
            "from_date": self.from_date,
            "to_date": self.to_date,
            "status": self.status,
            "attempt_count": self.attempt_count,
            "delivery_classification": self.delivery_classification,
            "last_http_status": self.last_http_status,
            "last_raw_sha256": self.last_raw_sha256,
            "last_raw_file_path": self.last_raw_file_path,
            "last_manifest_file_path": self.last_manifest_file_path,
            "last_error_type": self.last_error_type,
            "last_error_message": self.last_error_message,
            "last_retrieved_at_utc": self.last_retrieved_at_utc,
            "updated_at_utc": self.updated_at_utc,
        }


@dataclass(frozen=True)
class BackfillRunSummary:
    """Summary of one chunked historical backfill execution."""

    provider: str
    instrument_key: str
    symbol: str | None
    interval: str
    from_date: str
    to_date: str
    total_chunks: int
    skipped_completed: int
    fetched_succeeded: int
    fetched_no_data: int
    failed_retryable: int
    failed_permanent: int
    halted_early: bool
    halt_reason: str | None
    chunks: tuple[BackfillChunkRecord, ...]

    def to_dict(self) -> dict[str, object]:
        """Serialize to a deterministic JSON-compatible dictionary."""
        return {
            "provider": self.provider,
            "instrument_key": self.instrument_key,
            "symbol": self.symbol,
            "interval": self.interval,
            "from_date": self.from_date,
            "to_date": self.to_date,
            "total_chunks": self.total_chunks,
            "skipped_completed": self.skipped_completed,
            "fetched_succeeded": self.fetched_succeeded,
            "fetched_no_data": self.fetched_no_data,
            "failed_retryable": self.failed_retryable,
            "failed_permanent": self.failed_permanent,
            "halted_early": self.halted_early,
            "halt_reason": self.halt_reason,
            "chunks": [c.to_dict() for c in self.chunks],
        }


def _end_of_calendar_month(value: date) -> date:
    last_day = calendar.monthrange(value.year, value.month)[1]
    return date(value.year, value.month, last_day)


def _add_one_calendar_month(value: date) -> date:
    year = value.year + (1 if value.month == 12 else 0)
    month = 1 if value.month == 12 else value.month + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(value.day, last_day))


def plan_backfill_chunks(
    from_date: date,
    to_date: date,
    *,
    max_chunk_days: int | None = None,
    min_history_date: date = UPSTOX_MIN_MINUTE_HISTORY_DATE,
) -> tuple[BackfillChunk, ...]:
    """Split ``[from_date, to_date]`` into inclusive Upstox-compliant 5m chunks.

    Each chunk is guaranteed to satisfy ``chunk.to_date < _add_one_calendar_month(chunk.from_date)``
    (matching :func:`validate_historical_request`). When ``max_chunk_days`` is given
    (positive int), chunks are additionally capped to at most ``max_chunk_days`` inclusive
    calendar days.
    """
    if from_date > to_date:
        raise ValueError(
            f"from_date ({from_date.isoformat()}) exceeds to_date ({to_date.isoformat()})."
        )
    if from_date < min_history_date:
        raise ValueError(
            f"from_date ({from_date.isoformat()}) precedes provider floor "
            f"({min_history_date.isoformat()})."
        )
    if max_chunk_days is not None and (
        isinstance(max_chunk_days, bool)
        or not isinstance(max_chunk_days, int)
        or max_chunk_days < 1
    ):
        raise ValueError("max_chunk_days must be a positive integer when provided.")

    chunks: list[BackfillChunk] = []
    cursor = from_date
    while cursor <= to_date:
        month_end = _end_of_calendar_month(cursor)
        provider_cap = _add_one_calendar_month(cursor) - timedelta(days=1)
        chunk_end = min(month_end, provider_cap, to_date)
        if max_chunk_days is not None:
            chunk_end = min(chunk_end, cursor + timedelta(days=max_chunk_days - 1))
        chunks.append(BackfillChunk(from_date=cursor, to_date=chunk_end))
        cursor = chunk_end + timedelta(days=1)
    return tuple(chunks)


class RollingRateLimiter:
    """Deterministic sliding-window rate limiter respecting documented API limits.

    Defaults are deliberately conservative below Upstox's documented Standard API
    caps (50/s, 500/min, 2,000/30 min).
    """

    def __init__(
        self,
        *,
        max_per_second: int = 10,
        max_per_minute: int = 300,
        max_per_30_minutes: int = 1500,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if max_per_second < 1 or max_per_minute < 1 or max_per_30_minutes < 1:
            raise ValueError("Rate limiter thresholds must all be positive integers.")
        self._windows: tuple[tuple[float, int, deque[float]], ...] = (
            (1.0, max_per_second, deque()),
            (60.0, max_per_minute, deque()),
            (1800.0, max_per_30_minutes, deque()),
        )
        self._clock = clock_fn
        self._sleep = sleep_fn

    def acquire(self) -> float:
        """Wait if required so acquiring one request stays inside every window."""
        total_slept = 0.0
        while True:
            now = self._clock()
            wait_needed = 0.0
            for span, limit, timestamps in self._windows:
                while timestamps and now - timestamps[0] >= span:
                    timestamps.popleft()
                if len(timestamps) >= limit:
                    wait_needed = max(wait_needed, span - (now - timestamps[0]))
            if wait_needed <= 0.0:
                for _, _, timestamps in self._windows:
                    timestamps.append(now)
                return total_slept
            self._sleep(wait_needed)
            total_slept += wait_needed


_BACKFILL_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS backfill_chunks (
    provider TEXT NOT NULL,
    instrument_key TEXT NOT NULL,
    interval TEXT NOT NULL,
    from_date TEXT NOT NULL,
    to_date TEXT NOT NULL,
    status TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    delivery_classification TEXT,
    last_http_status INTEGER,
    last_raw_sha256 TEXT,
    last_raw_file_path TEXT,
    last_manifest_file_path TEXT,
    last_error_type TEXT,
    last_error_message TEXT,
    last_retrieved_at_utc TEXT,
    updated_at_utc TEXT NOT NULL,
    PRIMARY KEY (provider, instrument_key, interval, from_date, to_date)
);

CREATE TABLE IF NOT EXISTS backfill_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    instrument_key TEXT NOT NULL,
    interval TEXT NOT NULL,
    from_date TEXT NOT NULL,
    to_date TEXT NOT NULL,
    attempt_number INTEGER NOT NULL,
    attempted_at_utc TEXT NOT NULL,
    outcome_status TEXT NOT NULL,
    delivery_classification TEXT,
    http_status INTEGER,
    raw_sha256 TEXT,
    raw_file_path TEXT,
    manifest_file_path TEXT,
    error_type TEXT,
    error_message TEXT,
    FOREIGN KEY (provider, instrument_key, interval, from_date, to_date)
        REFERENCES backfill_chunks (provider, instrument_key, interval, from_date, to_date)
);
"""


def _row_to_chunk_record(row: sqlite3.Row) -> BackfillChunkRecord:
    return BackfillChunkRecord(
        provider=str(row["provider"]),
        instrument_key=str(row["instrument_key"]),
        interval=str(row["interval"]),
        from_date=str(row["from_date"]),
        to_date=str(row["to_date"]),
        status=str(row["status"]),
        attempt_count=int(row["attempt_count"]),
        delivery_classification=(
            str(row["delivery_classification"]) if row["delivery_classification"] else None
        ),
        last_http_status=(
            int(row["last_http_status"]) if row["last_http_status"] is not None else None
        ),
        last_raw_sha256=str(row["last_raw_sha256"]) if row["last_raw_sha256"] else None,
        last_raw_file_path=str(row["last_raw_file_path"]) if row["last_raw_file_path"] else None,
        last_manifest_file_path=(
            str(row["last_manifest_file_path"]) if row["last_manifest_file_path"] else None
        ),
        last_error_type=str(row["last_error_type"]) if row["last_error_type"] else None,
        last_error_message=str(row["last_error_message"]) if row["last_error_message"] else None,
        last_retrieved_at_utc=(
            str(row["last_retrieved_at_utc"]) if row["last_retrieved_at_utc"] else None
        ),
        updated_at_utc=str(row["updated_at_utc"]),
    )


class BackfillStateStore:
    """Durable local SQLite journal tracking chunk outcomes and delivery provenance."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._conn: sqlite3.Connection | None = None

    def __enter__(self) -> BackfillStateStore:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self._db_path, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = FULL")
            conn.executescript(_BACKFILL_SCHEMA_SQL)
            self._conn = conn
        return self._conn

    def get_chunk(
        self,
        *,
        provider: str,
        instrument_key: str,
        interval: str,
        chunk: BackfillChunk,
    ) -> BackfillChunkRecord | None:
        conn = self._connect()
        cur = conn.execute(
            """
            SELECT * FROM backfill_chunks
            WHERE provider = ? AND instrument_key = ? AND interval = ?
              AND from_date = ? AND to_date = ?
            """,
            (
                provider,
                instrument_key,
                interval,
                chunk.from_date.isoformat(),
                chunk.to_date.isoformat(),
            ),
        )
        row = cur.fetchone()
        return _row_to_chunk_record(row) if row is not None else None

    def fetch_chunks(
        self,
        *,
        provider: str | None = None,
        instrument_key: str | None = None,
        interval: str | None = None,
    ) -> tuple[BackfillChunkRecord, ...]:
        conn = self._connect()
        clauses: list[str] = []
        params: list[object] = []
        if provider is not None:
            clauses.append("provider = ?")
            params.append(provider)
        if instrument_key is not None:
            clauses.append("instrument_key = ?")
            params.append(instrument_key)
        if interval is not None:
            clauses.append("interval = ?")
            params.append(interval)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cur = conn.execute(
            f"SELECT * FROM backfill_chunks {where} "  # noqa: S608 - fixed static clauses
            "ORDER BY provider, instrument_key, interval, from_date, to_date",
            params,
        )
        return tuple(_row_to_chunk_record(r) for r in cur.fetchall())

    def fetch_attempts(
        self,
        *,
        instrument_key: str | None = None,
    ) -> tuple[dict[str, object], ...]:
        conn = self._connect()
        if instrument_key is not None:
            cur = conn.execute(
                "SELECT * FROM backfill_attempts WHERE instrument_key = ? ORDER BY id",
                (instrument_key,),
            )
        else:
            cur = conn.execute("SELECT * FROM backfill_attempts ORDER BY id")
        return tuple(dict(r) for r in cur.fetchall())

    def record_outcome(
        self,
        *,
        provider: str,
        instrument_key: str,
        interval: str,
        chunk: BackfillChunk,
        status: ChunkStatus,
        attempted_at_utc: str,
        http_status: int | None = None,
        raw_sha256: str | None = None,
        raw_file_path: str | None = None,
        manifest_file_path: str | None = None,
        error_type: str | None = None,
        error_message: str | None = None,
        retrieved_at_utc: str | None = None,
    ) -> BackfillChunkRecord:
        conn = self._connect()
        from_s = chunk.from_date.isoformat()
        to_s = chunk.to_date.isoformat()
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                """
                SELECT attempt_count, last_raw_sha256
                FROM backfill_chunks
                WHERE provider = ? AND instrument_key = ? AND interval = ?
                  AND from_date = ? AND to_date = ?
                """,
                (provider, instrument_key, interval, from_s, to_s),
            )
            existing = cur.fetchone()
            attempt_number = (int(existing["attempt_count"]) + 1) if existing else 1
            prior_sha = (
                str(existing["last_raw_sha256"])
                if existing and existing["last_raw_sha256"]
                else None
            )

            delivery: str | None = None
            if raw_sha256 is not None:
                if prior_sha is None:
                    delivery = DeliveryClassification.INITIAL_DELIVERY.value
                elif prior_sha == raw_sha256:
                    delivery = DeliveryClassification.IDENTICAL_DELIVERY.value
                else:
                    delivery = DeliveryClassification.CHANGED_DELIVERY.value

            # Keep last successful raw evidence pointer if a subsequent attempt failed.
            effective_sha = raw_sha256 if raw_sha256 is not None else prior_sha
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO backfill_chunks (
                        provider, instrument_key, interval, from_date, to_date, status,
                        attempt_count, delivery_classification, last_http_status,
                        last_raw_sha256, last_raw_file_path, last_manifest_file_path,
                        last_error_type, last_error_message, last_retrieved_at_utc, updated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        provider,
                        instrument_key,
                        interval,
                        from_s,
                        to_s,
                        status.value,
                        attempt_number,
                        delivery,
                        http_status,
                        effective_sha,
                        raw_file_path,
                        manifest_file_path,
                        error_type,
                        error_message,
                        retrieved_at_utc,
                        attempted_at_utc,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE backfill_chunks
                    SET status = ?,
                        attempt_count = ?,
                        delivery_classification = COALESCE(?, delivery_classification),
                        last_http_status = COALESCE(?, last_http_status),
                        last_raw_sha256 = ?,
                        last_raw_file_path = COALESCE(?, last_raw_file_path),
                        last_manifest_file_path = COALESCE(?, last_manifest_file_path),
                        last_error_type = ?,
                        last_error_message = ?,
                        last_retrieved_at_utc = COALESCE(?, last_retrieved_at_utc),
                        updated_at_utc = ?
                    WHERE provider = ? AND instrument_key = ? AND interval = ?
                      AND from_date = ? AND to_date = ?
                    """,
                    (
                        status.value,
                        attempt_number,
                        delivery,
                        http_status,
                        effective_sha,
                        raw_file_path,
                        manifest_file_path,
                        error_type,
                        error_message,
                        retrieved_at_utc,
                        attempted_at_utc,
                        provider,
                        instrument_key,
                        interval,
                        from_s,
                        to_s,
                    ),
                )
            conn.execute(
                """
                INSERT INTO backfill_attempts (
                    provider, instrument_key, interval, from_date, to_date,
                    attempt_number, attempted_at_utc, outcome_status, delivery_classification,
                    http_status, raw_sha256, raw_file_path, manifest_file_path,
                    error_type, error_message
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    provider,
                    instrument_key,
                    interval,
                    from_s,
                    to_s,
                    attempt_number,
                    attempted_at_utc,
                    status.value,
                    delivery,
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
        record = self.get_chunk(
            provider=provider,
            instrument_key=instrument_key,
            interval=interval,
            chunk=chunk,
        )
        if record is None:
            raise RuntimeError("Failed to reload persisted backfill chunk record.")
        return record


def run_backfill(
    provider: MarketDataProvider,
    *,
    state_store: BackfillStateStore,
    output_dir: Path,
    instrument_key: str,
    symbol: str | None,
    interval: str,
    from_date: date,
    to_date: date,
    max_chunk_days: int | None = None,
    instruments: Sequence[InstrumentRecord] | None = None,
    calendar: ExchangeCalendar | None = None,
    rate_limiter: RollingRateLimiter | None = None,
    refetch_completed: bool = False,
    source_commit_sha: str | None = None,
    now_fn: Callable[[], datetime] | None = None,
    stop_on_retryable_failure: bool = False,
    after_chunk_hook: Callable[[int, BackfillChunkRecord], None] | None = None,
) -> BackfillRunSummary:
    """Execute a resumable, idempotent, WORM-preserving chunked historical backfill."""
    chunks = plan_backfill_chunks(from_date, to_date, max_chunk_days=max_chunk_days)
    metadata = provider.get_provider_metadata()
    clock = now_fn if now_fn is not None else (lambda: datetime.now(UTC))
    limiter = rate_limiter if rate_limiter is not None else RollingRateLimiter()

    skipped = 0
    succeeded = 0
    no_data = 0
    failed_retryable = 0
    failed_permanent = 0
    halted = False
    halt_reason: str | None = None
    results: list[BackfillChunkRecord] = []

    for idx, chunk in enumerate(chunks):
        existing = state_store.get_chunk(
            provider=metadata.provider,
            instrument_key=instrument_key,
            interval=interval,
            chunk=chunk,
        )
        if (
            not refetch_completed
            and existing is not None
            and existing.status
            in {ChunkStatus.SUCCEEDED.value, ChunkStatus.SUCCEEDED_NO_DATA.value}
        ):
            skipped += 1
            results.append(existing)
            continue

        limiter.acquire()
        attempt_ts = clock().astimezone(UTC).isoformat()
        try:
            res = fetch_and_persist_sample_history(
                provider,
                instrument_key=instrument_key,
                symbol=symbol,
                interval=interval,
                from_date=chunk.from_date,
                to_date=chunk.to_date,
                output_dir=output_dir,
                calendar=calendar,
                instruments=instruments,
                source_commit_sha=source_commit_sha,
            )
        except (AuthenticationError, PermissionDeniedError, ProviderContractError) as exc:
            rec = state_store.record_outcome(
                provider=metadata.provider,
                instrument_key=instrument_key,
                interval=interval,
                chunk=chunk,
                status=ChunkStatus.FAILED_PERMANENT,
                attempted_at_utc=attempt_ts,
                error_type=type(exc).__name__,
                error_message=str(exc),
            )
            failed_permanent += 1
            results.append(rec)
            halted = True
            halt_reason = f"{type(exc).__name__} on {chunk.from_date}..{chunk.to_date}: {exc}"
            if after_chunk_hook is not None:
                after_chunk_hook(idx, rec)
            break
        except (RateLimitError, TransientProviderError) as exc:
            rec = state_store.record_outcome(
                provider=metadata.provider,
                instrument_key=instrument_key,
                interval=interval,
                chunk=chunk,
                status=ChunkStatus.FAILED_RETRYABLE,
                attempted_at_utc=attempt_ts,
                error_type=type(exc).__name__,
                error_message=str(exc),
            )
            failed_retryable += 1
            results.append(rec)
            if after_chunk_hook is not None:
                after_chunk_hook(idx, rec)
            if stop_on_retryable_failure:
                halted = True
                halt_reason = f"{type(exc).__name__} on {chunk.from_date}..{chunk.to_date}: {exc}"
                break
            continue

        chunk_status = (
            ChunkStatus.SUCCEEDED_NO_DATA
            if res.manifest.record_count == 0
            else ChunkStatus.SUCCEEDED
        )
        raw_rel = str(res.raw_path.relative_to(output_dir))
        manifest_rel = str(res.manifest_path.relative_to(output_dir))
        rec = state_store.record_outcome(
            provider=metadata.provider,
            instrument_key=instrument_key,
            interval=interval,
            chunk=chunk,
            status=chunk_status,
            attempted_at_utc=attempt_ts,
            http_status=res.http_status,
            raw_sha256=res.manifest.sha256,
            raw_file_path=raw_rel,
            manifest_file_path=manifest_rel,
            retrieved_at_utc=res.manifest.retrieved_at_utc,
        )
        if chunk_status == ChunkStatus.SUCCEEDED_NO_DATA:
            no_data += 1
        else:
            succeeded += 1
        results.append(rec)
        if after_chunk_hook is not None:
            after_chunk_hook(idx, rec)

    return BackfillRunSummary(
        provider=metadata.provider,
        instrument_key=instrument_key,
        symbol=symbol,
        interval=interval,
        from_date=from_date.isoformat(),
        to_date=to_date.isoformat(),
        total_chunks=len(chunks),
        skipped_completed=skipped,
        fetched_succeeded=succeeded,
        fetched_no_data=no_data,
        failed_retryable=failed_retryable,
        failed_permanent=failed_permanent,
        halted_early=halted,
        halt_reason=halt_reason,
        chunks=tuple(results),
    )
