"""Standard-library SQLite implementation of :class:`CanonicalStore` (Phase 2).

Design notes (see ``docs/DECISIONS/0001-phase-2-canonical-storage-sqlite.md``):
- Single-user private research storage with zero external services or packages.
- Strict ``UNIQUE`` and ``CHECK`` constraints enforce idempotency and data integrity
  at the database layer, not only in Python.
- Explicit ``BEGIN IMMEDIATE`` / ``COMMIT`` / ``ROLLBACK`` transactions ensure a
  failed batch never leaves partially committed canonical or quarantine data.
- Identical canonical replays are unchanged no-ops. Conflicting source values
  preserve the existing canonical row untouched and write the incoming row to
  ``quarantine_records`` with ``outcome='source_conflict'``.
- ``dry_run=True`` never creates or modifies the SQLite file.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from urllib.parse import quote

from fuzzy_journey.data.canonical.models import (
    CANONICAL_SCHEMA_VERSION,
    CanonicalCandle,
    CanonicalObservationRecord,
    IngestionRunSummary,
    NormalizationBatch,
    ObservationRevisionRecord,
    QuarantineRecord,
    RowOutcome,
    diff_canonical_fields,
)
from fuzzy_journey.data.canonical.normalizer import CanonicalPipelineError

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS canonical_candles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exchange TEXT NOT NULL CHECK (exchange = 'NSE'),
    segment TEXT NOT NULL CHECK (segment = 'NSE_EQ'),
    instrument_key TEXT NOT NULL,
    trading_symbol TEXT,
    interval TEXT NOT NULL CHECK (interval = '5m'),
    bar_start_utc TEXT NOT NULL CHECK (
        length(bar_start_utc) = 25 AND substr(bar_start_utc, -6) = '+00:00'
    ),
    bar_end_utc TEXT NOT NULL CHECK (
        length(bar_end_utc) = 25
        AND substr(bar_end_utc, -6) = '+00:00'
        AND julianday(bar_end_utc) > julianday(bar_start_utc)
        AND ROUND((julianday(bar_end_utc) - julianday(bar_start_utc)) * 86400.0) = 300
    ),
    exchange_local_date TEXT NOT NULL,
    exchange_local_time TEXT NOT NULL,
    original_source_timestamp TEXT NOT NULL,
    open REAL NOT NULL CHECK (
        typeof(open) IN ('integer','real') AND open > 0 AND open < 1.7976931348623157e308
    ),
    high REAL NOT NULL CHECK (
        typeof(high) IN ('integer','real') AND high > 0 AND high < 1.7976931348623157e308
    ),
    low REAL NOT NULL CHECK (
        typeof(low) IN ('integer','real') AND low > 0 AND low < 1.7976931348623157e308
    ),
    close REAL NOT NULL CHECK (
        typeof(close) IN ('integer','real') AND close > 0 AND close < 1.7976931348623157e308
    ),
    volume INTEGER NOT NULL CHECK (volume >= 0),
    open_interest INTEGER CHECK (open_interest IS NULL OR open_interest >= 0),
    session_class TEXT NOT NULL CHECK (
        session_class IN ('continuous', 'closing_auction', 'unclassified_extended')
    ),
    session_classification_version TEXT NOT NULL,
    session_schedule_id TEXT NOT NULL,
    cas_eligible_status TEXT NOT NULL,
    historical_cas_eligibility_status TEXT NOT NULL,
    provider TEXT NOT NULL,
    source_raw_sha256 TEXT NOT NULL,
    source_record_index INTEGER NOT NULL CHECK (source_record_index >= 0),
    ingested_at_utc TEXT NOT NULL,
    corporate_action_adjustment_status TEXT NOT NULL,
    normalization_version TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    quality_flags_json TEXT NOT NULL,
    CHECK (high >= low),
    CHECK (high >= open AND high >= close),
    CHECK (low <= open AND low <= close),
    UNIQUE (
        provider,
        instrument_key,
        interval,
        bar_start_utc,
        corporate_action_adjustment_status,
        normalization_version
    )
);

CREATE TABLE IF NOT EXISTS canonical_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_candle_id INTEGER NOT NULL REFERENCES canonical_candles(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    source_raw_sha256 TEXT NOT NULL,
    source_record_index INTEGER NOT NULL CHECK (source_record_index >= 0),
    original_source_timestamp TEXT NOT NULL,
    trading_symbol TEXT,
    raw_file_path TEXT NOT NULL,
    manifest_file_path TEXT NOT NULL,
    retrieved_at_utc TEXT NOT NULL,
    delivery_classification TEXT NOT NULL DEFAULT 'initial_delivery' CHECK (
        delivery_classification IN ('initial_delivery', 'identical_delivery')
    ),
    from_date TEXT,
    to_date TEXT,
    UNIQUE (canonical_candle_id, source_raw_sha256, source_record_index)
);

CREATE INDEX IF NOT EXISTS idx_observations_canonical
    ON canonical_observations (canonical_candle_id);

CREATE TRIGGER IF NOT EXISTS canonical_observations_reject_update
BEFORE UPDATE ON canonical_observations
BEGIN
    SELECT RAISE(ABORT, 'canonical_observations is append-only');
END;

CREATE TRIGGER IF NOT EXISTS canonical_observations_reject_delete
BEFORE DELETE ON canonical_observations
BEGIN
    SELECT RAISE(ABORT, 'canonical_observations is append-only');
END;

CREATE TABLE IF NOT EXISTS observation_revisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_candle_id INTEGER NOT NULL REFERENCES canonical_candles(id) ON DELETE CASCADE,
    prior_source_raw_sha256 TEXT NOT NULL,
    prior_source_record_index INTEGER NOT NULL CHECK (prior_source_record_index >= 0),
    incoming_source_raw_sha256 TEXT NOT NULL,
    incoming_source_record_index INTEGER NOT NULL CHECK (incoming_source_record_index >= 0),
    provider TEXT NOT NULL,
    instrument_key TEXT NOT NULL,
    interval TEXT NOT NULL,
    bar_start_utc TEXT NOT NULL,
    normalization_version TEXT NOT NULL,
    classification TEXT NOT NULL CHECK (classification = 'changed_delivery'),
    changed_fields_json TEXT NOT NULL,
    raw_payload_json TEXT NOT NULL,
    raw_file_path TEXT NOT NULL,
    manifest_file_path TEXT NOT NULL,
    from_date TEXT,
    to_date TEXT,
    retrieved_at_utc TEXT NOT NULL,
    ingested_at_utc TEXT NOT NULL,
    UNIQUE (
        canonical_candle_id,
        incoming_source_raw_sha256,
        incoming_source_record_index,
        normalization_version
    )
);

CREATE INDEX IF NOT EXISTS idx_revisions_canonical
    ON observation_revisions (canonical_candle_id);

CREATE TRIGGER IF NOT EXISTS observation_revisions_reject_update
BEFORE UPDATE ON observation_revisions
BEGIN
    SELECT RAISE(ABORT, 'observation_revisions is append-only');
END;

CREATE TRIGGER IF NOT EXISTS observation_revisions_reject_delete
BEFORE DELETE ON observation_revisions
BEGIN
    SELECT RAISE(ABORT, 'observation_revisions is append-only');
END;

CREATE INDEX IF NOT EXISTS idx_canonical_instrument_start
    ON canonical_candles (instrument_key, bar_start_utc);

CREATE INDEX IF NOT EXISTS idx_canonical_session_date
    ON canonical_candles (instrument_key, session_class, exchange_local_date);

CREATE TABLE IF NOT EXISTS quarantine_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    source_raw_sha256 TEXT NOT NULL,
    source_record_index INTEGER NOT NULL CHECK (source_record_index >= 0),
    normalization_version TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    instrument_key TEXT,
    trading_symbol TEXT,
    interval TEXT,
    original_source_timestamp TEXT,
    bar_start_utc TEXT,
    exchange_local_date TEXT,
    exchange_local_time TEXT,
    session_class TEXT,
    session_classification_version TEXT,
    session_schedule_id TEXT,
    cas_eligible_status TEXT,
    historical_cas_eligibility_status TEXT,
    corporate_action_adjustment_status TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('quarantined', 'source_conflict')),
    reason_codes_json TEXT NOT NULL,
    validation_messages_json TEXT NOT NULL,
    raw_payload_json TEXT NOT NULL,
    ingested_at_utc TEXT NOT NULL,
    source_raw_file_path TEXT,
    source_manifest_file_path TEXT,
    prior_canonical_candle_id INTEGER REFERENCES canonical_candles(id),
    prior_source_raw_sha256 TEXT,
    prior_source_record_index INTEGER,
    changed_fields_json TEXT,
    UNIQUE (
        provider,
        source_raw_sha256,
        source_record_index,
        normalization_version,
        outcome
    )
);

CREATE INDEX IF NOT EXISTS idx_quarantine_outcome_instrument
    ON quarantine_records (outcome, instrument_key, bar_start_utc);

CREATE TABLE IF NOT EXISTS ingestion_runs (
    run_id TEXT PRIMARY KEY,
    run_key TEXT NOT NULL,
    status TEXT NOT NULL,
    provider TEXT NOT NULL,
    instrument_key TEXT NOT NULL,
    trading_symbol TEXT,
    interval TEXT NOT NULL,
    from_date TEXT,
    to_date TEXT,
    raw_file_path TEXT NOT NULL,
    manifest_file_path TEXT NOT NULL,
    source_raw_sha256 TEXT NOT NULL,
    corporate_action_adjustment_status TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    normalization_version TEXT NOT NULL,
    session_classification_version TEXT NOT NULL,
    session_schedule_ids_json TEXT NOT NULL,
    session_schedule_sources_json TEXT NOT NULL,
    cas_eligible_status TEXT NOT NULL,
    historical_cas_eligibility_status TEXT NOT NULL,
    outlier_max_bar_range_pct REAL NOT NULL,
    ingested_at_utc TEXT NOT NULL,
    total_input_records INTEGER NOT NULL,
    accepted_inserted INTEGER NOT NULL,
    duplicate_unchanged INTEGER NOT NULL,
    quarantined INTEGER NOT NULL,
    source_conflicts INTEGER NOT NULL,
    zero_volume_accepted INTEGER NOT NULL,
    outlier_flagged_accepted INTEGER NOT NULL,
    continuous_accepted INTEGER NOT NULL,
    closing_auction_accepted INTEGER NOT NULL,
    missing_continuous_intervals_json TEXT NOT NULL,
    missing_closing_auction_intervals_json TEXT NOT NULL,
    missing_trading_dates_json TEXT NOT NULL,
    coverage_status TEXT NOT NULL,
    warnings_json TEXT NOT NULL,
    provenance TEXT NOT NULL,
    source_commit_sha TEXT,
    failure_reason TEXT
);
"""


def _compute_run_key(batch: NormalizationBatch) -> str:
    payload = "|".join(
        (
            batch.source.provider,
            batch.source.raw_sha256,
            batch.normalization_version,
            batch.schema_version,
        )
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _compute_run_id(batch: NormalizationBatch, *, dry_run: bool) -> str:
    payload = "|".join(
        (
            _compute_run_key(batch),
            batch.ingested_at_utc,
            "dry" if dry_run else "write",
        )
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def _row_to_canonical_candle(row: sqlite3.Row) -> CanonicalCandle:
    """Rehydrate a full :class:`CanonicalCandle` from a ``canonical_candles`` row."""
    return CanonicalCandle(
        exchange=str(row["exchange"]),
        segment=str(row["segment"]),
        instrument_key=str(row["instrument_key"]),
        trading_symbol=str(row["trading_symbol"]) if row["trading_symbol"] is not None else None,
        interval=str(row["interval"]),
        bar_start_utc=str(row["bar_start_utc"]),
        bar_end_utc=str(row["bar_end_utc"]),
        exchange_local_date=str(row["exchange_local_date"]),
        exchange_local_time=str(row["exchange_local_time"]),
        original_source_timestamp=str(row["original_source_timestamp"]),
        open=float(row["open"]),
        high=float(row["high"]),
        low=float(row["low"]),
        close=float(row["close"]),
        volume=int(row["volume"]),
        open_interest=int(row["open_interest"]) if row["open_interest"] is not None else None,
        session_class=str(row["session_class"]),
        session_classification_version=str(row["session_classification_version"]),
        session_schedule_id=str(row["session_schedule_id"]),
        cas_eligible_status=str(row["cas_eligible_status"]),
        historical_cas_eligibility_status=str(row["historical_cas_eligibility_status"]),
        provider=str(row["provider"]),
        source_raw_sha256=str(row["source_raw_sha256"]),
        source_record_index=int(row["source_record_index"]),
        ingested_at_utc=str(row["ingested_at_utc"]),
        corporate_action_adjustment_status=str(row["corporate_action_adjustment_status"]),
        normalization_version=str(row["normalization_version"]),
        schema_version=str(row["schema_version"]),
        quality_flags=tuple(json.loads(str(row["quality_flags_json"]))),
    )


def _compare_with_existing(
    existing_row: sqlite3.Row,
    incoming: CanonicalCandle,
) -> tuple[str, ...]:
    """Return sorted material canonical field names that differ (empty means unchanged)."""
    existing_candle = _row_to_canonical_candle(existing_row)
    return diff_canonical_fields(
        existing_candle.replay_equivalence_map(),
        incoming.replay_equivalence_map(),
    )


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    )
    return cur.fetchone() is not None


def _ensure_column(
    conn: sqlite3.Connection,
    table_name: str,
    column_name: str,
    column_ddl: str,
) -> None:
    """Add a backward-compatible nullable/defaulted column to an existing SQLite table."""
    existing_cols = {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table_name})")}
    if column_name not in existing_cols:
        conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_ddl}")


class SQLiteCanonicalStore:
    """Transactional, idempotent SQLite store for Phase 2 canonical market data."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._conn: sqlite3.Connection | None = None

    def __enter__(self) -> SQLiteCanonicalStore:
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
        """Return configured SQLite database file path."""
        return self._db_path

    def close(self) -> None:
        """Close the open write connection if any."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _open_write_connection(self) -> sqlite3.Connection:
        if self._conn is None:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self._db_path, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = FULL")
            conn.executescript(_SCHEMA_SQL)
            # Safe additive column migrations for pre-Phase-3.5 local SQLite databases.
            _ensure_column(
                conn,
                "canonical_observations",
                "delivery_classification",
                "TEXT NOT NULL DEFAULT 'initial_delivery'",
            )
            _ensure_column(conn, "canonical_observations", "from_date", "TEXT")
            _ensure_column(conn, "canonical_observations", "to_date", "TEXT")
            _ensure_column(
                conn,
                "quarantine_records",
                "prior_canonical_candle_id",
                "INTEGER REFERENCES canonical_candles(id)",
            )
            _ensure_column(conn, "quarantine_records", "prior_source_raw_sha256", "TEXT")
            _ensure_column(conn, "quarantine_records", "prior_source_record_index", "INTEGER")
            _ensure_column(conn, "quarantine_records", "changed_fields_json", "TEXT")
            conn.execute(
                "INSERT OR IGNORE INTO schema_meta (key, value) VALUES (?, ?)",
                ("canonical_schema_version", CANONICAL_SCHEMA_VERSION),
            )
            conn.execute(
                "INSERT OR IGNORE INTO schema_meta (key, value) VALUES (?, ?)",
                ("storage_backend", "sqlite"),
            )
            self._conn = conn
        return self._conn

    def _open_readonly_connection(self) -> sqlite3.Connection | None:
        if not self._db_path.is_file():
            return None
        uri = f"file:{quote(str(self._db_path.resolve()))}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def _build_conflict_record(
        self,
        candle: CanonicalCandle,
        *,
        batch: NormalizationBatch,
        existing_row: sqlite3.Row,
        changed_fields: tuple[str, ...],
    ) -> QuarantineRecord:
        if candle.source_record_index not in batch.raw_payload_by_index:
            raise CanonicalPipelineError(
                "Missing complete serialized source row in batch.raw_payload_by_index for "
                f"source_record_index={candle.source_record_index}; refusing lossy "
                "OHLCV reconstruction on cross-artifact conflict."
            )
        raw_payload = batch.raw_payload_by_index[candle.source_record_index]
        existing_map = _row_to_canonical_candle(existing_row).replay_equivalence_map()
        incoming_map = candle.replay_equivalence_map()
        diff_summary = ", ".join(
            f"{name}({existing_map.get(name)!r} != {incoming_map.get(name)!r})"
            for name in changed_fields
        )
        return QuarantineRecord(
            provider=candle.provider,
            source_raw_sha256=candle.source_raw_sha256,
            source_record_index=candle.source_record_index,
            normalization_version=candle.normalization_version,
            schema_version=candle.schema_version,
            instrument_key=candle.instrument_key,
            trading_symbol=candle.trading_symbol,
            interval=candle.interval,
            original_source_timestamp=candle.original_source_timestamp,
            bar_start_utc=candle.bar_start_utc,
            exchange_local_date=candle.exchange_local_date,
            exchange_local_time=candle.exchange_local_time,
            session_class=candle.session_class,
            session_classification_version=candle.session_classification_version,
            session_schedule_id=candle.session_schedule_id,
            cas_eligible_status=candle.cas_eligible_status,
            historical_cas_eligibility_status=candle.historical_cas_eligibility_status,
            corporate_action_adjustment_status=candle.corporate_action_adjustment_status,
            outcome=RowOutcome.SOURCE_CONFLICT.value,
            reason_codes=("SOURCE_VALUE_CONFLICT",),
            validation_messages=(
                f"Existing canonical row (sha256={existing_row['source_raw_sha256']}, "
                f"index={existing_row['source_record_index']}) differs from incoming row "
                f"(raw={batch.source.raw_file_path}, sha256={candle.source_raw_sha256}, "
                f"index={candle.source_record_index}) on fields: {diff_summary}; "
                "existing row preserved untouched and incoming row quarantined.",
            ),
            raw_payload_json=raw_payload,
            ingested_at_utc=candle.ingested_at_utc,
            source_raw_file_path=batch.source.raw_file_path,
            source_manifest_file_path=batch.source.manifest_file_path,
        )

    def _simulate_dry_run(
        self,
        batch: NormalizationBatch,
        *,
        source_commit_sha: str | None,
    ) -> IngestionRunSummary:
        accepted_inserted = 0
        dup_unchanged = batch.in_batch_duplicates_unchanged
        conflicts = batch.in_batch_source_conflicts
        conn = self._open_readonly_connection()
        try:
            has_table = conn is not None and _table_exists(conn, "canonical_candles")
            for candle in batch.accepted_candles:
                if conn is None or not has_table:
                    accepted_inserted += 1
                    continue
                cur = conn.execute(
                    """
                    SELECT *
                    FROM canonical_candles
                    WHERE provider = ?
                      AND instrument_key = ?
                      AND interval = ?
                      AND bar_start_utc = ?
                      AND corporate_action_adjustment_status = ?
                      AND normalization_version = ?
                    """,
                    (
                        candle.provider,
                        candle.instrument_key,
                        candle.interval,
                        candle.bar_start_utc,
                        candle.corporate_action_adjustment_status,
                        candle.normalization_version,
                    ),
                )
                existing = cur.fetchone()
                if existing is None:
                    accepted_inserted += 1
                elif not _compare_with_existing(existing, candle):
                    dup_unchanged += 1
                else:
                    conflicts += 1
        finally:
            if conn is not None:
                conn.close()

        quarantined_count = sum(
            1 for q in batch.quarantine_records if q.outcome == RowOutcome.QUARANTINED.value
        )
        return IngestionRunSummary(
            run_id=_compute_run_id(batch, dry_run=True),
            run_key=_compute_run_key(batch),
            status="DRY_RUN",
            dry_run=True,
            database_modified=False,
            provider=batch.source.provider,
            instrument_key=batch.source.instrument_key,
            trading_symbol=batch.source.trading_symbol,
            interval=batch.source.interval,
            from_date=batch.source.from_date,
            to_date=batch.source.to_date,
            raw_file_path=batch.source.raw_file_path,
            manifest_file_path=batch.source.manifest_file_path,
            source_raw_sha256=batch.source.raw_sha256,
            corporate_action_adjustment_status=batch.source.corporate_action_adjustment_status,
            schema_version=batch.schema_version,
            normalization_version=batch.normalization_version,
            session_classification_version=batch.session_classification_version,
            session_schedule_ids=batch.session_schedule_ids,
            session_schedule_sources=batch.session_schedule_sources,
            cas_eligible_status=batch.source.cas_eligible_status,
            historical_cas_eligibility_status=batch.historical_cas_eligibility_status,
            outlier_max_bar_range_pct=batch.outlier_max_bar_range_pct,
            ingested_at_utc=batch.ingested_at_utc,
            total_input_records=batch.total_input_records,
            accepted_inserted=accepted_inserted,
            duplicate_unchanged=dup_unchanged,
            quarantined=quarantined_count,
            source_conflicts=conflicts,
            zero_volume_accepted=batch.zero_volume_accepted,
            outlier_flagged_accepted=batch.outlier_flagged_accepted,
            continuous_accepted=batch.continuous_accepted,
            closing_auction_accepted=batch.closing_auction_accepted,
            missing_continuous_intervals=batch.missing_continuous_intervals,
            missing_closing_auction_intervals=batch.missing_closing_auction_intervals,
            missing_trading_dates=batch.missing_trading_dates,
            coverage_status=batch.coverage_status,
            warnings=batch.warnings,
            provenance=batch.source.provenance,
            source_commit_sha=source_commit_sha,
        )

    def ingest_batch(
        self,
        batch: NormalizationBatch,
        *,
        dry_run: bool = False,
        source_commit_sha: str | None = None,
        after_insert_hook: Callable[[int], None] | None = None,
    ) -> IngestionRunSummary:
        """Persist one normalized batch in a single atomic transaction."""
        if dry_run:
            return self._simulate_dry_run(batch, source_commit_sha=source_commit_sha)

        conn = self._open_write_connection()
        accepted_inserted = 0
        dup_unchanged = batch.in_batch_duplicates_unchanged
        conflicts = batch.in_batch_source_conflicts
        quarantine_to_write: list[
            tuple[QuarantineRecord, int | None, str | None, int | None, tuple[str, ...]]
        ] = [(q, None, None, None, ()) for q in batch.quarantine_records]
        revisions_to_write: list[tuple[object, ...]] = []
        quarantined_count = sum(
            1 for q in batch.quarantine_records if q.outcome == RowOutcome.QUARANTINED.value
        )

        conn.execute("BEGIN IMMEDIATE")
        try:
            for offset, candle in enumerate(batch.accepted_candles):
                cur = conn.execute(
                    """
                    SELECT *
                    FROM canonical_candles
                    WHERE provider = ?
                      AND instrument_key = ?
                      AND interval = ?
                      AND bar_start_utc = ?
                      AND corporate_action_adjustment_status = ?
                      AND normalization_version = ?
                    """,
                    (
                        candle.provider,
                        candle.instrument_key,
                        candle.interval,
                        candle.bar_start_utc,
                        candle.corporate_action_adjustment_status,
                        candle.normalization_version,
                    ),
                )
                existing = cur.fetchone()
                canonical_candle_id: int | None = None
                delivery_classification = "initial_delivery"
                if existing is None:
                    insert_cursor = conn.execute(
                        """
                        INSERT INTO canonical_candles (
                            exchange, segment, instrument_key, trading_symbol, interval,
                            bar_start_utc, bar_end_utc, exchange_local_date, exchange_local_time,
                            original_source_timestamp, open, high, low, close, volume,
                            open_interest, session_class, session_classification_version,
                            session_schedule_id, cas_eligible_status,
                            historical_cas_eligibility_status, provider, source_raw_sha256,
                            source_record_index, ingested_at_utc,
                            corporate_action_adjustment_status, normalization_version,
                            schema_version, quality_flags_json
                        ) VALUES (
                            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                            ?, ?, ?, ?, ?, ?, ?, ?, ?
                        )
                        """,
                        (
                            candle.exchange,
                            candle.segment,
                            candle.instrument_key,
                            candle.trading_symbol,
                            candle.interval,
                            candle.bar_start_utc,
                            candle.bar_end_utc,
                            candle.exchange_local_date,
                            candle.exchange_local_time,
                            candle.original_source_timestamp,
                            candle.open,
                            candle.high,
                            candle.low,
                            candle.close,
                            candle.volume,
                            candle.open_interest,
                            candle.session_class,
                            candle.session_classification_version,
                            candle.session_schedule_id,
                            candle.cas_eligible_status,
                            candle.historical_cas_eligibility_status,
                            candle.provider,
                            candle.source_raw_sha256,
                            candle.source_record_index,
                            candle.ingested_at_utc,
                            candle.corporate_action_adjustment_status,
                            candle.normalization_version,
                            candle.schema_version,
                            json.dumps(list(candle.quality_flags)),
                        ),
                    )
                    inserted_id = insert_cursor.lastrowid
                    if inserted_id is None:
                        raise CanonicalPipelineError(
                            "SQLite insert did not return a canonical candle ID."
                        )
                    canonical_candle_id = inserted_id
                    delivery_classification = "initial_delivery"
                    accepted_inserted += 1
                    if after_insert_hook is not None:
                        after_insert_hook(offset + 1)
                else:
                    changed_fields = _compare_with_existing(existing, candle)
                    existing_id = existing["id"]
                    if not isinstance(existing_id, int):
                        raise CanonicalPipelineError(
                            "Existing canonical candle has a missing or invalid database ID."
                        )
                    if not changed_fields:
                        canonical_candle_id = existing_id
                        delivery_classification = "identical_delivery"
                        dup_unchanged += 1
                    else:
                        conflicts += 1
                        conflict_rec = self._build_conflict_record(
                            candle,
                            batch=batch,
                            existing_row=existing,
                            changed_fields=changed_fields,
                        )
                        prior_sha = str(existing["source_raw_sha256"])
                        prior_idx = int(existing["source_record_index"])
                        quarantine_to_write.append(
                            (conflict_rec, existing_id, prior_sha, prior_idx, changed_fields)
                        )
                        revisions_to_write.append(
                            (
                                existing_id,
                                prior_sha,
                                prior_idx,
                                candle.source_raw_sha256,
                                candle.source_record_index,
                                candle.provider,
                                candle.instrument_key,
                                candle.interval,
                                candle.bar_start_utc,
                                candle.normalization_version,
                                "changed_delivery",
                                json.dumps(list(changed_fields)),
                                conflict_rec.raw_payload_json,
                                batch.source.raw_file_path,
                                batch.source.manifest_file_path,
                                batch.source.from_date,
                                batch.source.to_date,
                                batch.source.retrieved_at_utc,
                                candle.ingested_at_utc,
                            )
                        )

                if canonical_candle_id is not None:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO canonical_observations (
                            canonical_candle_id, provider, source_raw_sha256,
                            source_record_index, original_source_timestamp, trading_symbol,
                            raw_file_path, manifest_file_path, retrieved_at_utc,
                            delivery_classification, from_date, to_date
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            canonical_candle_id,
                            candle.provider,
                            candle.source_raw_sha256,
                            candle.source_record_index,
                            candle.original_source_timestamp,
                            candle.trading_symbol,
                            batch.source.raw_file_path,
                            batch.source.manifest_file_path,
                            batch.source.retrieved_at_utc,
                            delivery_classification,
                            batch.source.from_date,
                            batch.source.to_date,
                        ),
                    )

            for q, q_prior_id, q_prior_sha, q_prior_idx, q_changed in quarantine_to_write:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO quarantine_records (
                        provider, source_raw_sha256, source_record_index, normalization_version,
                        schema_version, instrument_key, trading_symbol, interval,
                        original_source_timestamp, bar_start_utc, exchange_local_date,
                        exchange_local_time, session_class, session_classification_version,
                        session_schedule_id, cas_eligible_status,
                        historical_cas_eligibility_status, corporate_action_adjustment_status,
                        outcome, reason_codes_json, validation_messages_json, raw_payload_json,
                        ingested_at_utc, source_raw_file_path, source_manifest_file_path,
                        prior_canonical_candle_id, prior_source_raw_sha256,
                        prior_source_record_index, changed_fields_json
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?
                    )
                    """,
                    (
                        q.provider,
                        q.source_raw_sha256,
                        q.source_record_index,
                        q.normalization_version,
                        q.schema_version,
                        q.instrument_key,
                        q.trading_symbol,
                        q.interval,
                        q.original_source_timestamp,
                        q.bar_start_utc,
                        q.exchange_local_date,
                        q.exchange_local_time,
                        q.session_class,
                        q.session_classification_version,
                        q.session_schedule_id,
                        q.cas_eligible_status,
                        q.historical_cas_eligibility_status,
                        q.corporate_action_adjustment_status,
                        q.outcome,
                        json.dumps(list(q.reason_codes)),
                        json.dumps(list(q.validation_messages)),
                        q.raw_payload_json,
                        q.ingested_at_utc,
                        q.source_raw_file_path,
                        q.source_manifest_file_path,
                        q_prior_id,
                        q_prior_sha,
                        q_prior_idx,
                        json.dumps(list(q_changed)) if q_changed else None,
                    ),
                )

            for rev in revisions_to_write:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO observation_revisions (
                        canonical_candle_id, prior_source_raw_sha256, prior_source_record_index,
                        incoming_source_raw_sha256, incoming_source_record_index, provider,
                        instrument_key, interval, bar_start_utc, normalization_version,
                        classification, changed_fields_json, raw_payload_json, raw_file_path,
                        manifest_file_path, from_date, to_date, retrieved_at_utc, ingested_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rev,
                )

            status = (
                "COMPLETED_WITH_QUARANTINE"
                if (quarantined_count > 0 or conflicts > 0)
                else "COMPLETED"
            )
            summary = IngestionRunSummary(
                run_id=_compute_run_id(batch, dry_run=False),
                run_key=_compute_run_key(batch),
                status=status,
                dry_run=False,
                database_modified=True,
                provider=batch.source.provider,
                instrument_key=batch.source.instrument_key,
                trading_symbol=batch.source.trading_symbol,
                interval=batch.source.interval,
                from_date=batch.source.from_date,
                to_date=batch.source.to_date,
                raw_file_path=batch.source.raw_file_path,
                manifest_file_path=batch.source.manifest_file_path,
                source_raw_sha256=batch.source.raw_sha256,
                corporate_action_adjustment_status=batch.source.corporate_action_adjustment_status,
                schema_version=batch.schema_version,
                normalization_version=batch.normalization_version,
                session_classification_version=batch.session_classification_version,
                session_schedule_ids=batch.session_schedule_ids,
                session_schedule_sources=batch.session_schedule_sources,
                cas_eligible_status=batch.source.cas_eligible_status,
                historical_cas_eligibility_status=batch.historical_cas_eligibility_status,
                outlier_max_bar_range_pct=batch.outlier_max_bar_range_pct,
                ingested_at_utc=batch.ingested_at_utc,
                total_input_records=batch.total_input_records,
                accepted_inserted=accepted_inserted,
                duplicate_unchanged=dup_unchanged,
                quarantined=quarantined_count,
                source_conflicts=conflicts,
                zero_volume_accepted=batch.zero_volume_accepted,
                outlier_flagged_accepted=batch.outlier_flagged_accepted,
                continuous_accepted=batch.continuous_accepted,
                closing_auction_accepted=batch.closing_auction_accepted,
                missing_continuous_intervals=batch.missing_continuous_intervals,
                missing_closing_auction_intervals=batch.missing_closing_auction_intervals,
                missing_trading_dates=batch.missing_trading_dates,
                coverage_status=batch.coverage_status,
                warnings=batch.warnings,
                provenance=batch.source.provenance,
                source_commit_sha=source_commit_sha,
            )

            conn.execute(
                """
                INSERT OR REPLACE INTO ingestion_runs (
                    run_id, run_key, status, provider, instrument_key, trading_symbol,
                    interval, from_date, to_date, raw_file_path, manifest_file_path,
                    source_raw_sha256, corporate_action_adjustment_status, schema_version,
                    normalization_version, session_classification_version,
                    session_schedule_ids_json, session_schedule_sources_json,
                    cas_eligible_status, historical_cas_eligibility_status,
                    outlier_max_bar_range_pct, ingested_at_utc, total_input_records,
                    accepted_inserted, duplicate_unchanged, quarantined, source_conflicts,
                    zero_volume_accepted, outlier_flagged_accepted, continuous_accepted,
                    closing_auction_accepted, missing_continuous_intervals_json,
                    missing_closing_auction_intervals_json, missing_trading_dates_json,
                    coverage_status, warnings_json, provenance, source_commit_sha, failure_reason
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                (
                    summary.run_id,
                    summary.run_key,
                    summary.status,
                    summary.provider,
                    summary.instrument_key,
                    summary.trading_symbol,
                    summary.interval,
                    summary.from_date,
                    summary.to_date,
                    summary.raw_file_path,
                    summary.manifest_file_path,
                    summary.source_raw_sha256,
                    summary.corporate_action_adjustment_status,
                    summary.schema_version,
                    summary.normalization_version,
                    summary.session_classification_version,
                    json.dumps(list(summary.session_schedule_ids)),
                    json.dumps(list(summary.session_schedule_sources)),
                    summary.cas_eligible_status,
                    summary.historical_cas_eligibility_status,
                    summary.outlier_max_bar_range_pct,
                    summary.ingested_at_utc,
                    summary.total_input_records,
                    summary.accepted_inserted,
                    summary.duplicate_unchanged,
                    summary.quarantined,
                    summary.source_conflicts,
                    summary.zero_volume_accepted,
                    summary.outlier_flagged_accepted,
                    summary.continuous_accepted,
                    summary.closing_auction_accepted,
                    json.dumps(list(summary.missing_continuous_intervals)),
                    json.dumps(list(summary.missing_closing_auction_intervals)),
                    json.dumps(list(summary.missing_trading_dates)),
                    summary.coverage_status,
                    json.dumps(list(summary.warnings)),
                    summary.provenance,
                    summary.source_commit_sha,
                    summary.failure_reason,
                ),
            )
            conn.execute("COMMIT")
            return summary
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    def fetch_canonical_candles(
        self,
        *,
        instrument_key: str | None = None,
        session_class: str | None = None,
        normalization_version: str | None = None,
    ) -> tuple[CanonicalCandle, ...]:
        """Return stored canonical candles matching optional filters."""
        conn = self._open_readonly_connection()
        if conn is None:
            return ()
        try:
            if not _table_exists(conn, "canonical_candles"):
                return ()
            clauses: list[str] = []
            params: list[object] = []
            if instrument_key is not None:
                clauses.append("instrument_key = ?")
                params.append(instrument_key)
            if session_class is not None:
                clauses.append("session_class = ?")
                params.append(session_class)
            if normalization_version is not None:
                clauses.append("normalization_version = ?")
                params.append(normalization_version)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            cur = conn.execute(
                f"SELECT * FROM canonical_candles {where} "  # noqa: S608 - fixed static clauses
                "ORDER BY instrument_key, bar_start_utc, normalization_version",
                params,
            )
            return tuple(_row_to_canonical_candle(r) for r in cur.fetchall())
        finally:
            conn.close()

    def fetch_quarantine_records(
        self,
        *,
        instrument_key: str | None = None,
        outcome: str | None = None,
        normalization_version: str | None = None,
    ) -> tuple[QuarantineRecord, ...]:
        """Return stored quarantine and source-conflict evidence rows."""
        conn = self._open_readonly_connection()
        if conn is None:
            return ()
        try:
            if not _table_exists(conn, "quarantine_records"):
                return ()
            clauses: list[str] = []
            params: list[object] = []
            if instrument_key is not None:
                clauses.append("instrument_key = ?")
                params.append(instrument_key)
            if outcome is not None:
                clauses.append("outcome = ?")
                params.append(outcome)
            if normalization_version is not None:
                clauses.append("normalization_version = ?")
                params.append(normalization_version)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            cur = conn.execute(
                f"SELECT * FROM quarantine_records {where} "  # noqa: S608 - fixed static clauses
                "ORDER BY source_raw_sha256, source_record_index, outcome",
                params,
            )
            return tuple(
                QuarantineRecord(
                    provider=str(r["provider"]),
                    source_raw_sha256=str(r["source_raw_sha256"]),
                    source_record_index=int(r["source_record_index"]),
                    normalization_version=str(r["normalization_version"]),
                    schema_version=str(r["schema_version"]),
                    instrument_key=str(r["instrument_key"]) if r["instrument_key"] else None,
                    trading_symbol=str(r["trading_symbol"]) if r["trading_symbol"] else None,
                    interval=str(r["interval"]) if r["interval"] else None,
                    original_source_timestamp=(
                        str(r["original_source_timestamp"])
                        if r["original_source_timestamp"]
                        else None
                    ),
                    bar_start_utc=str(r["bar_start_utc"]) if r["bar_start_utc"] else None,
                    exchange_local_date=(
                        str(r["exchange_local_date"]) if r["exchange_local_date"] else None
                    ),
                    exchange_local_time=(
                        str(r["exchange_local_time"]) if r["exchange_local_time"] else None
                    ),
                    session_class=str(r["session_class"]) if r["session_class"] else None,
                    session_classification_version=(
                        str(r["session_classification_version"])
                        if r["session_classification_version"]
                        else None
                    ),
                    session_schedule_id=(
                        str(r["session_schedule_id"]) if r["session_schedule_id"] else None
                    ),
                    cas_eligible_status=(
                        str(r["cas_eligible_status"]) if r["cas_eligible_status"] else None
                    ),
                    historical_cas_eligibility_status=(
                        str(r["historical_cas_eligibility_status"])
                        if r["historical_cas_eligibility_status"]
                        else None
                    ),
                    corporate_action_adjustment_status=str(r["corporate_action_adjustment_status"]),
                    outcome=str(r["outcome"]),
                    reason_codes=tuple(json.loads(str(r["reason_codes_json"]))),
                    validation_messages=tuple(json.loads(str(r["validation_messages_json"]))),
                    raw_payload_json=str(r["raw_payload_json"]),
                    ingested_at_utc=str(r["ingested_at_utc"]),
                    source_raw_file_path=(
                        str(r["source_raw_file_path"]) if r["source_raw_file_path"] else None
                    ),
                    source_manifest_file_path=(
                        str(r["source_manifest_file_path"])
                        if r["source_manifest_file_path"]
                        else None
                    ),
                )
                for r in cur.fetchall()
            )
        finally:
            conn.close()

    def fetch_canonical_observations(
        self,
        *,
        instrument_key: str | None = None,
    ) -> tuple[CanonicalObservationRecord, ...]:
        """Return append-only delivery provenance observations linked to canonical candles."""
        conn = self._open_readonly_connection()
        if conn is None:
            return ()
        try:
            if not _table_exists(conn, "canonical_observations"):
                return ()
            cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(canonical_observations)")
            }
            has_cls = "delivery_classification" in cols
            has_dates = "from_date" in cols and "to_date" in cols
            if instrument_key is not None:
                cur = conn.execute(
                    """
                    SELECT o.* FROM canonical_observations o
                    JOIN canonical_candles c ON c.id = o.canonical_candle_id
                    WHERE c.instrument_key = ?
                    ORDER BY o.canonical_candle_id, o.source_raw_sha256, o.source_record_index
                    """,
                    (instrument_key,),
                )
            else:
                cur = conn.execute(
                    "SELECT * FROM canonical_observations "
                    "ORDER BY canonical_candle_id, source_raw_sha256, source_record_index"
                )
            return tuple(
                CanonicalObservationRecord(
                    observation_id=int(r["id"]),
                    canonical_candle_id=int(r["canonical_candle_id"]),
                    provider=str(r["provider"]),
                    source_raw_sha256=str(r["source_raw_sha256"]),
                    source_record_index=int(r["source_record_index"]),
                    original_source_timestamp=str(r["original_source_timestamp"]),
                    trading_symbol=str(r["trading_symbol"]) if r["trading_symbol"] else None,
                    raw_file_path=str(r["raw_file_path"]),
                    manifest_file_path=str(r["manifest_file_path"]),
                    retrieved_at_utc=str(r["retrieved_at_utc"]),
                    delivery_classification=(
                        str(r["delivery_classification"]) if has_cls else "initial_delivery"
                    ),
                    from_date=str(r["from_date"]) if (has_dates and r["from_date"]) else None,
                    to_date=str(r["to_date"]) if (has_dates and r["to_date"]) else None,
                )
                for r in cur.fetchall()
            )
        finally:
            conn.close()

    def fetch_observation_revisions(
        self,
        *,
        instrument_key: str | None = None,
    ) -> tuple[ObservationRevisionRecord, ...]:
        """Return append-only changed-value vendor deliveries linked to prior canonical rows."""
        conn = self._open_readonly_connection()
        if conn is None:
            return ()
        try:
            if not _table_exists(conn, "observation_revisions"):
                return ()
            if instrument_key is not None:
                cur = conn.execute(
                    "SELECT * FROM observation_revisions WHERE instrument_key = ? "
                    "ORDER BY instrument_key, bar_start_utc, incoming_source_raw_sha256, "
                    "incoming_source_record_index",
                    (instrument_key,),
                )
            else:
                cur = conn.execute(
                    "SELECT * FROM observation_revisions "
                    "ORDER BY instrument_key, bar_start_utc, incoming_source_raw_sha256, "
                    "incoming_source_record_index"
                )
            return tuple(
                ObservationRevisionRecord(
                    revision_id=int(r["id"]),
                    canonical_candle_id=int(r["canonical_candle_id"]),
                    prior_source_raw_sha256=str(r["prior_source_raw_sha256"]),
                    prior_source_record_index=int(r["prior_source_record_index"]),
                    incoming_source_raw_sha256=str(r["incoming_source_raw_sha256"]),
                    incoming_source_record_index=int(r["incoming_source_record_index"]),
                    provider=str(r["provider"]),
                    instrument_key=str(r["instrument_key"]),
                    interval=str(r["interval"]),
                    bar_start_utc=str(r["bar_start_utc"]),
                    normalization_version=str(r["normalization_version"]),
                    classification=str(r["classification"]),
                    changed_fields=tuple(json.loads(str(r["changed_fields_json"]))),
                    raw_payload_json=str(r["raw_payload_json"]),
                    raw_file_path=str(r["raw_file_path"]),
                    manifest_file_path=str(r["manifest_file_path"]),
                    from_date=str(r["from_date"]) if r["from_date"] else None,
                    to_date=str(r["to_date"]) if r["to_date"] else None,
                    retrieved_at_utc=str(r["retrieved_at_utc"]),
                    ingested_at_utc=str(r["ingested_at_utc"]),
                )
                for r in cur.fetchall()
            )
        finally:
            conn.close()

    def fetch_ingestion_runs(self) -> tuple[IngestionRunSummary, ...]:
        """Return recorded ingestion runs ordered by ingestion timestamp and run ID."""
        conn = self._open_readonly_connection()
        if conn is None:
            return ()
        try:
            if not _table_exists(conn, "ingestion_runs"):
                return ()
            cur = conn.execute("SELECT * FROM ingestion_runs ORDER BY ingested_at_utc, run_id")
            return tuple(
                IngestionRunSummary(
                    run_id=str(r["run_id"]),
                    run_key=str(r["run_key"]),
                    status=str(r["status"]),
                    dry_run=False,
                    database_modified=True,
                    provider=str(r["provider"]),
                    instrument_key=str(r["instrument_key"]),
                    trading_symbol=str(r["trading_symbol"]) if r["trading_symbol"] else None,
                    interval=str(r["interval"]),
                    from_date=str(r["from_date"]) if r["from_date"] else None,
                    to_date=str(r["to_date"]) if r["to_date"] else None,
                    raw_file_path=str(r["raw_file_path"]),
                    manifest_file_path=str(r["manifest_file_path"]),
                    source_raw_sha256=str(r["source_raw_sha256"]),
                    corporate_action_adjustment_status=str(r["corporate_action_adjustment_status"]),
                    schema_version=str(r["schema_version"]),
                    normalization_version=str(r["normalization_version"]),
                    session_classification_version=str(r["session_classification_version"]),
                    session_schedule_ids=tuple(json.loads(str(r["session_schedule_ids_json"]))),
                    session_schedule_sources=tuple(
                        json.loads(str(r["session_schedule_sources_json"]))
                    ),
                    cas_eligible_status=str(r["cas_eligible_status"]),
                    historical_cas_eligibility_status=str(r["historical_cas_eligibility_status"]),
                    outlier_max_bar_range_pct=float(r["outlier_max_bar_range_pct"]),
                    ingested_at_utc=str(r["ingested_at_utc"]),
                    total_input_records=int(r["total_input_records"]),
                    accepted_inserted=int(r["accepted_inserted"]),
                    duplicate_unchanged=int(r["duplicate_unchanged"]),
                    quarantined=int(r["quarantined"]),
                    source_conflicts=int(r["source_conflicts"]),
                    zero_volume_accepted=int(r["zero_volume_accepted"]),
                    outlier_flagged_accepted=int(r["outlier_flagged_accepted"]),
                    continuous_accepted=int(r["continuous_accepted"]),
                    closing_auction_accepted=int(r["closing_auction_accepted"]),
                    missing_continuous_intervals=tuple(
                        json.loads(str(r["missing_continuous_intervals_json"]))
                    ),
                    missing_closing_auction_intervals=tuple(
                        json.loads(str(r["missing_closing_auction_intervals_json"]))
                    ),
                    missing_trading_dates=tuple(json.loads(str(r["missing_trading_dates_json"]))),
                    coverage_status=str(r["coverage_status"]),
                    warnings=tuple(json.loads(str(r["warnings_json"]))),
                    provenance=str(r["provenance"]),
                    source_commit_sha=str(r["source_commit_sha"])
                    if r["source_commit_sha"]
                    else None,
                    failure_reason=str(r["failure_reason"]) if r["failure_reason"] else None,
                )
                for r in cur.fetchall()
            )
        finally:
            conn.close()
