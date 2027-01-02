"""Versioned canonical SQLite store (schema 2.0) supporting equities AND indices.

Kept strictly separate from Phase 2 :class:`SQLiteCanonicalStore` so legacy
10-symbol canonical databases and v1/v2/v3 snapshots remain untouched.

Key design guarantees:
- ``instrument_kind`` (``EQUITY`` | ``INDEX``) participates directly in the
  canonical uniqueness key and segment consistency ``CHECK`` constraint.
- ``volume`` is non-null ``>= 0`` for equities and nullable (never fabricated
  zero) for price indices, accompanied by ``volume_availability`` and
  ``oi_availability`` provenance columns.
- ``canonical_observations_v2`` and ``observation_revisions_v2`` are strictly
  append-only via SQLite ``BEFORE UPDATE`` / ``BEFORE DELETE`` triggers.
- Point-in-time index membership lives in the separate ``index_membership``
  relation table (never hard-coded onto candles) so warm-up/out-of-index bars
  remain cleanly distinguishable from in-index constituent observations.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from urllib.parse import quote

from fuzzy_journey.data.universes.nifty50 import Nifty50Registry

NIFTY50_CANONICAL_SCHEMA_VERSION = "2.0"
INSTRUMENT_KIND_EQUITY = "EQUITY"
INSTRUMENT_KIND_INDEX = "INDEX"

_SCHEMA_V2_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS universe_registry_meta (
    registry_id TEXT NOT NULL,
    registry_version TEXT NOT NULL,
    registry_sha256 TEXT NOT NULL,
    coverage_start TEXT NOT NULL,
    coverage_end TEXT NOT NULL,
    index_instrument_key TEXT NOT NULL,
    loaded_at_utc TEXT NOT NULL,
    PRIMARY KEY (registry_id, registry_version, registry_sha256)
);

CREATE TABLE IF NOT EXISTS index_membership (
    index_symbol TEXT NOT NULL,
    security_id TEXT NOT NULL,
    trading_symbol TEXT NOT NULL,
    isin TEXT,
    instrument_key TEXT,
    effective_from TEXT NOT NULL,
    effective_to TEXT,
    announcement_date TEXT,
    event_type TEXT NOT NULL,
    is_temporary_spinoff INTEGER NOT NULL CHECK (is_temporary_spinoff IN (0, 1)),
    trading_listed_from TEXT,
    evidence_status TEXT NOT NULL,
    provider_availability TEXT NOT NULL,
    source_refs_json TEXT NOT NULL,
    registry_version TEXT NOT NULL,
    registry_sha256 TEXT NOT NULL,
    PRIMARY KEY (index_symbol, security_id, effective_from, registry_sha256)
);

CREATE INDEX IF NOT EXISTS idx_membership_key_dates
    ON index_membership (instrument_key, effective_from, effective_to);

CREATE TABLE IF NOT EXISTS canonical_candles_v2 (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    instrument_kind TEXT NOT NULL CHECK (instrument_kind IN ('EQUITY', 'INDEX')),
    exchange TEXT NOT NULL CHECK (exchange = 'NSE'),
    segment TEXT NOT NULL CHECK (
        (instrument_kind = 'EQUITY' AND segment = 'NSE_EQ')
        OR (instrument_kind = 'INDEX' AND segment = 'NSE_INDEX')
    ),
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
    volume INTEGER CHECK (
        (instrument_kind = 'EQUITY' AND volume IS NOT NULL AND volume >= 0)
        OR (instrument_kind = 'INDEX' AND (volume IS NULL OR volume >= 0))
    ),
    open_interest INTEGER CHECK (open_interest IS NULL OR open_interest >= 0),
    volume_availability TEXT NOT NULL,
    oi_availability TEXT NOT NULL,
    session_class TEXT NOT NULL CHECK (
        session_class IN ('continuous', 'closing_auction', 'unclassified_extended')
    ),
    session_classification_version TEXT NOT NULL,
    session_schedule_id TEXT NOT NULL,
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
        instrument_kind,
        instrument_key,
        interval,
        bar_start_utc,
        corporate_action_adjustment_status,
        normalization_version
    )
);

CREATE INDEX IF NOT EXISTS idx_candles_v2_key_date
    ON canonical_candles_v2 (instrument_kind, instrument_key, exchange_local_date);

CREATE INDEX IF NOT EXISTS idx_candles_v2_key_start
    ON canonical_candles_v2 (instrument_kind, instrument_key, bar_start_utc);

CREATE TABLE IF NOT EXISTS canonical_observations_v2 (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_candle_id INTEGER NOT NULL REFERENCES canonical_candles_v2(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    source_raw_sha256 TEXT NOT NULL,
    source_record_index INTEGER NOT NULL CHECK (source_record_index >= 0),
    original_source_timestamp TEXT NOT NULL,
    trading_symbol TEXT,
    raw_file_path TEXT NOT NULL,
    manifest_file_path TEXT NOT NULL,
    retrieved_at_utc TEXT NOT NULL,
    delivery_classification TEXT NOT NULL CHECK (
        delivery_classification IN ('initial_delivery', 'identical_delivery')
    ),
    from_date TEXT,
    to_date TEXT,
    UNIQUE (canonical_candle_id, source_raw_sha256, source_record_index)
);

CREATE TRIGGER IF NOT EXISTS canonical_observations_v2_reject_update
BEFORE UPDATE ON canonical_observations_v2
BEGIN
    SELECT RAISE(ABORT, 'canonical_observations_v2 is append-only');
END;

CREATE TRIGGER IF NOT EXISTS canonical_observations_v2_reject_delete
BEFORE DELETE ON canonical_observations_v2
BEGIN
    SELECT RAISE(ABORT, 'canonical_observations_v2 is append-only');
END;

CREATE TABLE IF NOT EXISTS observation_revisions_v2 (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_candle_id INTEGER NOT NULL REFERENCES canonical_candles_v2(id) ON DELETE CASCADE,
    instrument_kind TEXT NOT NULL CHECK (instrument_kind IN ('EQUITY', 'INDEX')),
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

CREATE TRIGGER IF NOT EXISTS observation_revisions_v2_reject_update
BEFORE UPDATE ON observation_revisions_v2
BEGIN
    SELECT RAISE(ABORT, 'observation_revisions_v2 is append-only');
END;

CREATE TRIGGER IF NOT EXISTS observation_revisions_v2_reject_delete
BEFORE DELETE ON observation_revisions_v2
BEGIN
    SELECT RAISE(ABORT, 'observation_revisions_v2 is append-only');
END;

CREATE TABLE IF NOT EXISTS quarantine_records_v2 (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    instrument_kind TEXT CHECK (instrument_kind IS NULL OR instrument_kind IN ('EQUITY', 'INDEX')),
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
    outcome TEXT NOT NULL CHECK (outcome IN ('quarantined', 'source_conflict')),
    reason_codes_json TEXT NOT NULL,
    validation_messages_json TEXT NOT NULL,
    raw_payload_json TEXT NOT NULL,
    ingested_at_utc TEXT NOT NULL,
    source_raw_file_path TEXT,
    source_manifest_file_path TEXT,
    UNIQUE (
        provider,
        source_raw_sha256,
        source_record_index,
        normalization_version,
        outcome
    )
);

CREATE TABLE IF NOT EXISTS ingestion_runs_v2 (
    run_id TEXT PRIMARY KEY,
    instrument_kind TEXT NOT NULL CHECK (instrument_kind IN ('EQUITY', 'INDEX')),
    provider TEXT NOT NULL,
    instrument_key TEXT NOT NULL,
    trading_symbol TEXT,
    interval TEXT NOT NULL,
    from_date TEXT,
    to_date TEXT,
    raw_file_path TEXT NOT NULL,
    manifest_file_path TEXT NOT NULL,
    source_raw_sha256 TEXT NOT NULL,
    total_input_records INTEGER NOT NULL,
    accepted_inserted INTEGER NOT NULL,
    duplicate_unchanged INTEGER NOT NULL,
    quarantined INTEGER NOT NULL,
    source_conflicts INTEGER NOT NULL,
    ingested_at_utc TEXT NOT NULL,
    status TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class CanonicalCandleV2:
    """Unified immutable equity/index 5-minute canonical candle (schema 2.0)."""

    instrument_kind: str  # "EQUITY" | "INDEX"
    exchange: str
    segment: str
    instrument_key: str
    trading_symbol: str | None
    interval: str
    bar_start_utc: str
    bar_end_utc: str
    exchange_local_date: str
    exchange_local_time: str
    original_source_timestamp: str
    open: float
    high: float
    low: float
    close: float
    volume: int | None
    open_interest: int | None
    volume_availability: str
    oi_availability: str
    session_class: str
    session_classification_version: str
    session_schedule_id: str
    provider: str
    source_raw_sha256: str
    source_record_index: int
    ingested_at_utc: str
    corporate_action_adjustment_status: str
    normalization_version: str
    schema_version: str = NIFTY50_CANONICAL_SCHEMA_VERSION
    quality_flags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.instrument_kind == INSTRUMENT_KIND_EQUITY:
            if self.segment != "NSE_EQ":
                raise ValueError("EQUITY candle segment must be 'NSE_EQ'.")
            if self.volume is None or self.volume < 0:
                raise ValueError("EQUITY candle volume must be a non-negative integer.")
        elif self.instrument_kind == INSTRUMENT_KIND_INDEX:
            if self.segment != "NSE_INDEX":
                raise ValueError("INDEX candle segment must be 'NSE_INDEX'.")
            if self.volume is not None and self.volume < 0:
                raise ValueError("INDEX candle volume cannot be negative when present.")
        else:
            raise ValueError(f"Unsupported instrument_kind {self.instrument_kind!r}.")

    def equivalence_map(self) -> dict[str, object]:
        """Return semantic fields for replay-duplicate vs changed-delivery detection."""
        return {
            "instrument_kind": self.instrument_kind,
            "exchange": self.exchange,
            "segment": self.segment,
            "instrument_key": self.instrument_key,
            "interval": self.interval,
            "bar_start_utc": self.bar_start_utc,
            "bar_end_utc": self.bar_end_utc,
            "exchange_local_date": self.exchange_local_date,
            "exchange_local_time": self.exchange_local_time,
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "volume": self.volume,
            "open_interest": self.open_interest,
            "volume_availability": self.volume_availability,
            "oi_availability": self.oi_availability,
            "session_class": self.session_class,
            "session_classification_version": self.session_classification_version,
            "session_schedule_id": self.session_schedule_id,
            "provider": self.provider,
            "corporate_action_adjustment_status": self.corporate_action_adjustment_status,
            "normalization_version": self.normalization_version,
            "schema_version": self.schema_version,
            "quality_flags": tuple(sorted(set(self.quality_flags))),
        }


@dataclass(frozen=True)
class QuarantineRecordV2:
    """Quarantined or conflicting row preserved verbatim in schema 2.0 store."""

    instrument_kind: str | None
    provider: str
    source_raw_sha256: str
    source_record_index: int
    normalization_version: str
    schema_version: str
    instrument_key: str | None
    trading_symbol: str | None
    interval: str | None
    original_source_timestamp: str | None
    bar_start_utc: str | None
    exchange_local_date: str | None
    exchange_local_time: str | None
    outcome: str
    reason_codes: tuple[str, ...]
    validation_messages: tuple[str, ...]
    raw_payload_json: str
    ingested_at_utc: str
    source_raw_file_path: str | None = None
    source_manifest_file_path: str | None = None


@dataclass(frozen=True)
class V2IngestCounts:
    """Atomic write outcome counts for one v2 batch."""

    accepted_inserted: int
    duplicate_unchanged: int
    quarantined: int
    source_conflicts: int


class Nifty50CanonicalStore:
    """Transactional, append-only SQLite store for NIFTY 50 equities and index (v2.0)."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._conn: sqlite3.Connection | None = None

    def __enter__(self) -> Nifty50CanonicalStore:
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

    def _connect_write(self) -> sqlite3.Connection:
        if self._conn is None:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self._db_path, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = FULL")
            conn.executescript(_SCHEMA_V2_SQL)
            conn.execute(
                "INSERT OR IGNORE INTO schema_meta (key, value) VALUES (?, ?)",
                ("canonical_schema_version", NIFTY50_CANONICAL_SCHEMA_VERSION),
            )
            self._conn = conn
        return self._conn

    def _connect_readonly(self) -> sqlite3.Connection | None:
        if not self._db_path.is_file():
            return None
        uri = f"file:{quote(str(self._db_path.resolve()))}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def load_membership_registry(self, registry: Nifty50Registry, *, loaded_at_utc: str) -> int:
        """Persist versioned point-in-time membership rows idempotently."""
        conn = self._connect_write()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """
                INSERT OR IGNORE INTO universe_registry_meta (
                    registry_id, registry_version, registry_sha256,
                    coverage_start, coverage_end, index_instrument_key, loaded_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    registry.registry_id,
                    registry.registry_version,
                    registry.registry_sha256,
                    registry.coverage_start.isoformat(),
                    registry.coverage_end.isoformat(),
                    registry.index_definition.instrument_key,
                    loaded_at_utc,
                ),
            )
            for p in registry.membership_periods:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO index_membership (
                        index_symbol, security_id, trading_symbol, isin, instrument_key,
                        effective_from, effective_to, announcement_date, event_type,
                        is_temporary_spinoff, trading_listed_from, evidence_status,
                        provider_availability, source_refs_json, registry_version, registry_sha256
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        p.index_symbol,
                        p.security_id,
                        p.trading_symbol,
                        p.isin,
                        p.instrument_key,
                        p.effective_from.isoformat(),
                        p.effective_to.isoformat() if p.effective_to else None,
                        p.announcement_date.isoformat() if p.announcement_date else None,
                        p.event_type,
                        1 if p.is_temporary_spinoff else 0,
                        p.trading_listed_from.isoformat() if p.trading_listed_from else None,
                        p.evidence_status,
                        p.provider_availability,
                        json.dumps(list(p.source_refs)),
                        registry.registry_version,
                        registry.registry_sha256,
                    ),
                )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        return len(registry.membership_periods)

    def ingest_candles(
        self,
        *,
        run_id: str,
        candles: Sequence[CanonicalCandleV2],
        quarantine_records: Sequence[QuarantineRecordV2],
        raw_payload_by_index: dict[int, str],
        instrument_kind: str,
        provider: str,
        instrument_key: str,
        trading_symbol: str | None,
        interval: str,
        from_date: str | None,
        to_date: str | None,
        raw_file_path: str,
        manifest_file_path: str,
        source_raw_sha256: str,
        retrieved_at_utc: str,
        ingested_at_utc: str,
        total_input_records: int,
    ) -> V2IngestCounts:
        """Persist equity or index candles atomically with append-only delivery & revisions."""
        conn = self._connect_write()
        inserted = 0
        dup_unchanged = 0
        conflicts = 0
        quarantined_count = len(quarantine_records)
        conn.execute("BEGIN IMMEDIATE")
        try:
            for c in candles:
                cur = conn.execute(
                    """
                    SELECT * FROM canonical_candles_v2
                    WHERE provider = ?
                      AND instrument_kind = ?
                      AND instrument_key = ?
                      AND interval = ?
                      AND bar_start_utc = ?
                      AND corporate_action_adjustment_status = ?
                      AND normalization_version = ?
                    """,
                    (
                        c.provider,
                        c.instrument_kind,
                        c.instrument_key,
                        c.interval,
                        c.bar_start_utc,
                        c.corporate_action_adjustment_status,
                        c.normalization_version,
                    ),
                )
                existing = cur.fetchone()
                if existing is None:
                    ic = conn.execute(
                        """
                        INSERT INTO canonical_candles_v2 (
                            instrument_kind, exchange, segment, instrument_key, trading_symbol,
                            interval, bar_start_utc, bar_end_utc, exchange_local_date,
                            exchange_local_time, original_source_timestamp, open, high, low, close,
                            volume, open_interest, volume_availability, oi_availability,
                            session_class, session_classification_version, session_schedule_id,
                            provider, source_raw_sha256, source_record_index, ingested_at_utc,
                            corporate_action_adjustment_status, normalization_version,
                            schema_version, quality_flags_json
                        ) VALUES (
                            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                        )
                        """,
                        (
                            c.instrument_kind,
                            c.exchange,
                            c.segment,
                            c.instrument_key,
                            c.trading_symbol,
                            c.interval,
                            c.bar_start_utc,
                            c.bar_end_utc,
                            c.exchange_local_date,
                            c.exchange_local_time,
                            c.original_source_timestamp,
                            c.open,
                            c.high,
                            c.low,
                            c.close,
                            c.volume,
                            c.open_interest,
                            c.volume_availability,
                            c.oi_availability,
                            c.session_class,
                            c.session_classification_version,
                            c.session_schedule_id,
                            c.provider,
                            c.source_raw_sha256,
                            c.source_record_index,
                            c.ingested_at_utc,
                            c.corporate_action_adjustment_status,
                            c.normalization_version,
                            c.schema_version,
                            json.dumps(list(c.quality_flags)),
                        ),
                    )
                    candle_id = int(ic.lastrowid or 0)
                    inserted += 1
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO canonical_observations_v2 (
                            canonical_candle_id, provider, source_raw_sha256,
                            source_record_index, original_source_timestamp, trading_symbol,
                            raw_file_path, manifest_file_path, retrieved_at_utc,
                            delivery_classification, from_date, to_date
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'initial_delivery', ?, ?)
                        """,
                        (
                            candle_id,
                            c.provider,
                            c.source_raw_sha256,
                            c.source_record_index,
                            c.original_source_timestamp,
                            c.trading_symbol,
                            raw_file_path,
                            manifest_file_path,
                            retrieved_at_utc,
                            from_date,
                            to_date,
                        ),
                    )
                else:
                    existing_map = {
                        "instrument_kind": str(existing["instrument_kind"]),
                        "exchange": str(existing["exchange"]),
                        "segment": str(existing["segment"]),
                        "instrument_key": str(existing["instrument_key"]),
                        "interval": str(existing["interval"]),
                        "bar_start_utc": str(existing["bar_start_utc"]),
                        "bar_end_utc": str(existing["bar_end_utc"]),
                        "exchange_local_date": str(existing["exchange_local_date"]),
                        "exchange_local_time": str(existing["exchange_local_time"]),
                        "open": float(existing["open"]),
                        "high": float(existing["high"]),
                        "low": float(existing["low"]),
                        "close": float(existing["close"]),
                        "volume": int(existing["volume"])
                        if existing["volume"] is not None
                        else None,
                        "open_interest": int(existing["open_interest"])
                        if existing["open_interest"] is not None
                        else None,
                        "volume_availability": str(existing["volume_availability"]),
                        "oi_availability": str(existing["oi_availability"]),
                        "session_class": str(existing["session_class"]),
                        "session_classification_version": str(
                            existing["session_classification_version"]
                        ),
                        "session_schedule_id": str(existing["session_schedule_id"]),
                        "provider": str(existing["provider"]),
                        "corporate_action_adjustment_status": str(
                            existing["corporate_action_adjustment_status"]
                        ),
                        "normalization_version": str(existing["normalization_version"]),
                        "schema_version": str(existing["schema_version"]),
                        "quality_flags": tuple(
                            sorted(set(json.loads(str(existing["quality_flags_json"]))))
                        ),
                    }
                    inc_map = c.equivalence_map()
                    changed = sorted(
                        k for k in set(existing_map) | set(inc_map) if existing_map[k] != inc_map[k]
                    )
                    candle_id = int(existing["id"])
                    if not changed:
                        dup_unchanged += 1
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO canonical_observations_v2 (
                                canonical_candle_id, provider, source_raw_sha256,
                                source_record_index, original_source_timestamp, trading_symbol,
                                raw_file_path, manifest_file_path, retrieved_at_utc,
                                delivery_classification, from_date, to_date
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'identical_delivery', ?, ?)
                            """,
                            (
                                candle_id,
                                c.provider,
                                c.source_raw_sha256,
                                c.source_record_index,
                                c.original_source_timestamp,
                                c.trading_symbol,
                                raw_file_path,
                                manifest_file_path,
                                retrieved_at_utc,
                                from_date,
                                to_date,
                            ),
                        )
                    else:
                        conflicts += 1
                        raw_json = raw_payload_by_index.get(c.source_record_index, "{}")
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO observation_revisions_v2 (
                                canonical_candle_id, instrument_kind, prior_source_raw_sha256,
                                prior_source_record_index, incoming_source_raw_sha256,
                                incoming_source_record_index, provider, instrument_key, interval,
                                bar_start_utc, normalization_version, classification,
                                changed_fields_json, raw_payload_json, raw_file_path,
                                manifest_file_path, from_date, to_date, retrieved_at_utc,
                                ingested_at_utc
                            ) VALUES (
                                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'changed_delivery',
                                ?, ?, ?, ?, ?, ?, ?, ?
                            )
                            """,
                            (
                                candle_id,
                                c.instrument_kind,
                                str(existing["source_raw_sha256"]),
                                int(existing["source_record_index"]),
                                c.source_raw_sha256,
                                c.source_record_index,
                                c.provider,
                                c.instrument_key,
                                c.interval,
                                c.bar_start_utc,
                                c.normalization_version,
                                json.dumps(changed),
                                raw_json,
                                raw_file_path,
                                manifest_file_path,
                                from_date,
                                to_date,
                                retrieved_at_utc,
                                c.ingested_at_utc,
                            ),
                        )
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO quarantine_records_v2 (
                                instrument_kind, provider, source_raw_sha256, source_record_index,
                                normalization_version, schema_version, instrument_key,
                                trading_symbol, interval, original_source_timestamp,
                                bar_start_utc, exchange_local_date, exchange_local_time,
                                outcome, reason_codes_json, validation_messages_json,
                                raw_payload_json, ingested_at_utc, source_raw_file_path,
                                source_manifest_file_path
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'source_conflict',
                                      ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                c.instrument_kind,
                                c.provider,
                                c.source_raw_sha256,
                                c.source_record_index,
                                c.normalization_version,
                                c.schema_version,
                                c.instrument_key,
                                c.trading_symbol,
                                c.interval,
                                c.original_source_timestamp,
                                c.bar_start_utc,
                                c.exchange_local_date,
                                c.exchange_local_time,
                                json.dumps(["SOURCE_VALUE_CONFLICT"]),
                                json.dumps([f"Changed fields: {', '.join(changed)}"]),
                                raw_json,
                                c.ingested_at_utc,
                                raw_file_path,
                                manifest_file_path,
                            ),
                        )

            for q in quarantine_records:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO quarantine_records_v2 (
                        instrument_kind, provider, source_raw_sha256, source_record_index,
                        normalization_version, schema_version, instrument_key, trading_symbol,
                        interval, original_source_timestamp, bar_start_utc, exchange_local_date,
                        exchange_local_time, outcome, reason_codes_json, validation_messages_json,
                        raw_payload_json, ingested_at_utc, source_raw_file_path,
                        source_manifest_file_path
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        q.instrument_kind,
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
                        q.outcome,
                        json.dumps(list(q.reason_codes)),
                        json.dumps(list(q.validation_messages)),
                        q.raw_payload_json,
                        q.ingested_at_utc,
                        q.source_raw_file_path or raw_file_path,
                        q.source_manifest_file_path or manifest_file_path,
                    ),
                )

            run_status = (
                "COMPLETED_WITH_QUARANTINE" if (quarantined_count or conflicts) else "COMPLETED"
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO ingestion_runs_v2 (
                    run_id, instrument_kind, provider, instrument_key, trading_symbol, interval,
                    from_date, to_date, raw_file_path, manifest_file_path, source_raw_sha256,
                    total_input_records, accepted_inserted, duplicate_unchanged, quarantined,
                    source_conflicts, ingested_at_utc, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    instrument_kind,
                    provider,
                    instrument_key,
                    trading_symbol,
                    interval,
                    from_date,
                    to_date,
                    raw_file_path,
                    manifest_file_path,
                    source_raw_sha256,
                    total_input_records,
                    inserted,
                    dup_unchanged,
                    quarantined_count,
                    conflicts,
                    ingested_at_utc,
                    run_status,
                ),
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        return V2IngestCounts(
            accepted_inserted=inserted,
            duplicate_unchanged=dup_unchanged,
            quarantined=quarantined_count,
            source_conflicts=conflicts,
        )

    def count_summary(self) -> dict[str, int]:
        """Return read-only row counts across v2 canonical tables."""
        conn = self._connect_readonly()
        if conn is None:
            return {
                "equity_candles": 0,
                "index_candles": 0,
                "observations": 0,
                "revisions": 0,
                "quarantine": 0,
                "membership_periods": 0,
            }
        try:

            def _scalar(sql: str) -> int:
                row = conn.execute(sql).fetchone()
                return int(row[0]) if row else 0

            return {
                "equity_candles": _scalar(
                    "SELECT COUNT(*) FROM canonical_candles_v2 WHERE instrument_kind='EQUITY'"
                ),
                "index_candles": _scalar(
                    "SELECT COUNT(*) FROM canonical_candles_v2 WHERE instrument_kind='INDEX'"
                ),
                "observations": _scalar("SELECT COUNT(*) FROM canonical_observations_v2"),
                "revisions": _scalar("SELECT COUNT(*) FROM observation_revisions_v2"),
                "quarantine": _scalar("SELECT COUNT(*) FROM quarantine_records_v2"),
                "membership_periods": _scalar("SELECT COUNT(*) FROM index_membership"),
            }
        finally:
            conn.close()
