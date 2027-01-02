"""Append-only durable audit storage for Phase 4 signal events (SQLite).

Design notes (aligned with ``ARCHITECTURE.md`` § Phase 4 and Phase 2 SQLite pattern):
- Separate dedicated database path — never opens or modifies canonical candle databases.
- Modular ``SignalStore`` protocol decouples callers from SQLite so PostgreSQL can
  replace it later if concurrency/throughput requires it.
- ``WAL``, ``synchronous=FULL``, ``foreign_keys=ON``, strict ``CHECK`` constraints,
  and ``BEFORE UPDATE`` / ``BEFORE DELETE`` triggers enforce append-only immutability
  at the database layer, not only in Python.
- Identical replays are idempotent no-ops (``duplicate_unchanged``). Differing content
  claiming an existing ``signal_id`` or ``run_id`` raises :class:`SignalStoreError` and
  rolls back the transaction atomically.
- ``dry_run=True`` validates batches without creating or mutating any database file.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Protocol
from urllib.parse import quote

from fuzzy_journey.signals.config import SIGNAL_SCHEMA_VERSION
from fuzzy_journey.signals.models import (
    SignalBatchResult,
    SignalRecord,
    compute_replay_digest,
    compute_signal_id,
    parse_utc_iso_strict,
)

SIGNAL_STORE_SCHEMA_VERSION = "1.0"

_SIGNAL_STORE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS signal_runs (
    run_id TEXT PRIMARY KEY CHECK (length(run_id) > 0),
    instrument_key TEXT,
    rule_id TEXT NOT NULL,
    rule_version TEXT NOT NULL,
    rule_approval_status TEXT NOT NULL,
    config_hash TEXT NOT NULL CHECK (length(config_hash) = 64),
    replay_digest TEXT NOT NULL CHECK (length(replay_digest) = 64),
    event_count INTEGER NOT NULL CHECK (event_count >= 0),
    recorded_at_utc TEXT NOT NULL,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS signal_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id TEXT NOT NULL UNIQUE CHECK (length(signal_id) = 64),
    run_id TEXT NOT NULL REFERENCES signal_runs(run_id),
    exchange TEXT NOT NULL,
    segment TEXT NOT NULL,
    instrument_key TEXT NOT NULL,
    trading_symbol TEXT,
    interval TEXT NOT NULL CHECK (interval = '5m'),
    bar_start_utc TEXT NOT NULL,
    bar_end_utc TEXT NOT NULL CHECK (
        julianday(bar_end_utc) > julianday(bar_start_utc)
        AND ROUND((julianday(bar_end_utc) - julianday(bar_start_utc)) * 86400.0) = 300
    ),
    signal_timestamp_utc TEXT NOT NULL CHECK (signal_timestamp_utc = bar_end_utc),
    data_watermark_utc TEXT NOT NULL,
    exchange_local_date TEXT NOT NULL,
    exchange_local_time TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('BUY SETUP', 'SELL SETUP', 'WAIT', 'NO TRADE')),
    lifecycle_state TEXT NOT NULL CHECK (
        lifecycle_state IN ('forming', 'confirmed', 'invalidated', 'expired')
    ),
    informational_only INTEGER NOT NULL CHECK (informational_only IN (0, 1)),
    long_only_cash_mode INTEGER NOT NULL CHECK (long_only_cash_mode IN (0, 1)),
    is_closed_bar_immutable INTEGER NOT NULL CHECK (is_closed_bar_immutable IN (0, 1)),
    rule_id TEXT NOT NULL,
    rule_version TEXT NOT NULL,
    rule_approval_status TEXT NOT NULL,
    signal_schema_version TEXT NOT NULL,
    signal_engine_version TEXT NOT NULL,
    firewall_policy_version TEXT NOT NULL,
    config_hash TEXT NOT NULL CHECK (length(config_hash) = 64),
    firewall_passed INTEGER NOT NULL CHECK (firewall_passed IN (0, 1)),
    reason_codes_json TEXT NOT NULL,
    input_features_json TEXT NOT NULL,
    invalidation_conditions_json TEXT NOT NULL,
    expires_after_bars INTEGER,
    expires_after_bar_start_utc TEXT,
    confidence_json TEXT NOT NULL,
    explanation_json TEXT NOT NULL,
    input_dataset_fingerprint TEXT CHECK (
        input_dataset_fingerprint IS NULL OR length(input_dataset_fingerprint) = 64
    ),
    supersedes_signal_id TEXT CHECK (
        supersedes_signal_id IS NULL OR length(supersedes_signal_id) = 64
    ),
    active_setup_signal_id TEXT CHECK (
        active_setup_signal_id IS NULL OR length(active_setup_signal_id) = 64
    ),
    canonical_payload_json TEXT NOT NULL,
    CHECK (NOT (lifecycle_state = 'forming' AND action IN ('BUY SETUP', 'SELL SETUP'))),
    CHECK (NOT (lifecycle_state = 'forming' AND is_closed_bar_immutable = 1)),
    CHECK (NOT (lifecycle_state != 'forming' AND is_closed_bar_immutable = 0)),
    CHECK (NOT (firewall_passed = 0 AND action IN ('BUY SETUP', 'SELL SETUP'))),
    CHECK (NOT (supersedes_signal_id IS NOT NULL AND active_setup_signal_id IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS idx_signal_events_inst_bar
    ON signal_events (instrument_key, bar_start_utc, seq);

CREATE INDEX IF NOT EXISTS idx_signal_events_run
    ON signal_events (run_id, seq);

CREATE TRIGGER IF NOT EXISTS trg_signal_runs_no_update
BEFORE UPDATE ON signal_runs
BEGIN
    SELECT RAISE(ABORT, 'signal_runs is append-only; UPDATE forbidden');
END;

CREATE TRIGGER IF NOT EXISTS trg_signal_runs_no_delete
BEFORE DELETE ON signal_runs
BEGIN
    SELECT RAISE(ABORT, 'signal_runs is append-only; DELETE forbidden');
END;

CREATE TRIGGER IF NOT EXISTS trg_signal_events_no_update
BEFORE UPDATE ON signal_events
BEGIN
    SELECT RAISE(ABORT, 'signal_events is append-only; UPDATE forbidden');
END;

CREATE TRIGGER IF NOT EXISTS trg_signal_events_no_delete
BEFORE DELETE ON signal_events
BEGIN
    SELECT RAISE(ABORT, 'signal_events is append-only; DELETE forbidden');
END;
"""


class SignalStoreError(RuntimeError):
    """Raised on signal-store integrity, immutability, or conflict failures."""


@dataclass(frozen=True)
class SignalAppendSummary:
    """Result summary from persisting one ``SignalBatchResult``."""

    run_id: str
    replay_digest: str
    inserted_events: int
    duplicate_events: int
    dry_run: bool


def _canonical_json(value: object) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def _derive_run_id(result: SignalBatchResult) -> str:
    seed = _canonical_json(
        {
            "config_hash": result.summary.config_hash,
            "event_count": result.summary.event_count,
            "instrument_key": result.summary.instrument_key,
            "replay_digest": result.summary.replay_digest,
            "signal_schema_version": result.summary.signal_schema_version,
        }
    )
    return f"sigrun_{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:24]}"


class SignalStore(Protocol):
    """Storage abstraction for durable append-only Phase 4 signal audit events."""

    def append_batch(
        self,
        result: SignalBatchResult,
        *,
        recorded_at_utc: str,
        run_id: str | None = None,
        notes: str | None = None,
        dry_run: bool = False,
    ) -> SignalAppendSummary: ...

    def get_event_payload(self, signal_id: str) -> dict[str, object] | None: ...

    def list_event_payloads(
        self,
        *,
        instrument_key: str | None = None,
        run_id: str | None = None,
    ) -> tuple[dict[str, object], ...]: ...

    def verify_integrity(self) -> tuple[int, int]: ...


class SQLiteSignalStore:
    """Standard-library SQLite append-only store for Phase 4 signal audit records."""

    def __init__(self, db_path: str | Path, *, read_only: bool = False) -> None:
        self._db_path = Path(db_path)
        self._read_only = read_only
        self._conn: sqlite3.Connection | None = None

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _connect(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        if self._read_only:
            if not self._db_path.is_file():
                raise SignalStoreError(f"Signal store database does not exist: {self._db_path}")
            uri = f"file:{quote(str(self._db_path.resolve()), safe='/:')}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON;")
            self._conn = conn
            return conn
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = FULL;")
        conn.executescript(_SIGNAL_STORE_SCHEMA_SQL)
        conn.execute(
            "INSERT OR IGNORE INTO schema_meta (key, value) VALUES (?, ?)",
            ("signal_store_schema_version", SIGNAL_STORE_SCHEMA_VERSION),
        )
        conn.execute(
            "INSERT OR IGNORE INTO schema_meta (key, value) VALUES (?, ?)",
            ("signal_schema_version", SIGNAL_SCHEMA_VERSION),
        )
        self._conn = conn
        return conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> SQLiteSignalStore:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    def _validate_batch_linkage(
        self,
        events: tuple[SignalRecord, ...],
        existing_ids: set[str],
    ) -> None:
        seen = set(existing_ids)
        for ev in events:
            if ev.supersedes_signal_id is not None and ev.supersedes_signal_id not in seen:
                raise SignalStoreError(
                    f"Event {ev.signal_id} supersedes unknown signal_id {ev.supersedes_signal_id}."
                )
            if ev.active_setup_signal_id is not None and ev.active_setup_signal_id not in seen:
                raise SignalStoreError(
                    f"Event {ev.signal_id} references unknown active_setup_signal_id "
                    f"{ev.active_setup_signal_id}."
                )
            seen.add(ev.signal_id)

    def append_batch(
        self,
        result: SignalBatchResult,
        *,
        recorded_at_utc: str,
        run_id: str | None = None,
        notes: str | None = None,
        dry_run: bool = False,
    ) -> SignalAppendSummary:
        if not isinstance(result, SignalBatchResult):
            raise TypeError("result must be a SignalBatchResult.")
        norm_recorded = parse_utc_iso_strict(recorded_at_utc, "recorded_at_utc").isoformat()
        computed_digest = compute_replay_digest(result.events)
        if computed_digest != result.summary.replay_digest:
            raise SignalStoreError(
                f"Batch replay_digest mismatch: expected {computed_digest}, "
                f"got {result.summary.replay_digest}."
            )
        if len(result.events) != result.summary.event_count:
            raise SignalStoreError(
                f"Batch event_count mismatch: summary={result.summary.event_count}, "
                f"actual={len(result.events)}."
            )
        resolved_run_id = run_id if run_id is not None else _derive_run_id(result)
        if not resolved_run_id or not resolved_run_id.strip():
            raise SignalStoreError("run_id must be a non-empty string.")

        if dry_run:
            self._validate_batch_linkage(result.events, set())
            return SignalAppendSummary(
                run_id=resolved_run_id,
                replay_digest=computed_digest,
                inserted_events=len(result.events),
                duplicate_events=0,
                dry_run=True,
            )

        if self._read_only:
            raise SignalStoreError("Cannot append to a read-only SQLiteSignalStore.")

        conn = self._connect()
        inserted = 0
        duplicates = 0
        conn.execute("BEGIN IMMEDIATE;")
        try:
            existing_run = conn.execute(
                "SELECT replay_digest, event_count, config_hash FROM signal_runs WHERE run_id = ?",
                (resolved_run_id,),
            ).fetchone()
            if existing_run is not None:
                if (
                    existing_run["replay_digest"] != computed_digest
                    or existing_run["event_count"] != len(result.events)
                    or existing_run["config_hash"] != result.summary.config_hash
                ):
                    raise SignalStoreError(
                        f"Run ID collision for {resolved_run_id!r} with differing batch metadata."
                    )
            else:
                conn.execute(
                    """
                    INSERT INTO signal_runs (
                        run_id, instrument_key, rule_id, rule_version, rule_approval_status,
                        config_hash, replay_digest, event_count, recorded_at_utc, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        resolved_run_id,
                        result.summary.instrument_key,
                        result.summary.rule_id,
                        result.summary.rule_version,
                        result.summary.rule_approval_status,
                        result.summary.config_hash,
                        computed_digest,
                        len(result.events),
                        norm_recorded,
                        notes,
                    ),
                )

            existing_id_rows = conn.execute("SELECT signal_id FROM signal_events").fetchall()
            existing_ids = {str(r["signal_id"]) for r in existing_id_rows}
            self._validate_batch_linkage(result.events, existing_ids)

            for ev in result.events:
                payload_dict = ev.to_dict()
                payload_json = _canonical_json(payload_dict)
                existing_ev = conn.execute(
                    "SELECT canonical_payload_json FROM signal_events WHERE signal_id = ?",
                    (ev.signal_id,),
                ).fetchone()
                if existing_ev is not None:
                    if existing_ev["canonical_payload_json"] != payload_json:
                        raise SignalStoreError(
                            f"Signal ID conflict for {ev.signal_id}: stored payload differs."
                        )
                    duplicates += 1
                    continue

                conn.execute(
                    """
                    INSERT INTO signal_events (
                        signal_id, run_id, exchange, segment, instrument_key, trading_symbol,
                        interval, bar_start_utc, bar_end_utc, signal_timestamp_utc,
                        data_watermark_utc, exchange_local_date, exchange_local_time,
                        action, lifecycle_state, informational_only, long_only_cash_mode,
                        is_closed_bar_immutable, rule_id, rule_version, rule_approval_status,
                        signal_schema_version, signal_engine_version, firewall_policy_version,
                        config_hash, firewall_passed, reason_codes_json, input_features_json,
                        invalidation_conditions_json, expires_after_bars,
                        expires_after_bar_start_utc, confidence_json, explanation_json,
                        input_dataset_fingerprint, supersedes_signal_id, active_setup_signal_id,
                        canonical_payload_json
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?,
                        ?, ?, ?,
                        ?, ?, ?,
                        ?
                    )
                    """,
                    (
                        ev.signal_id,
                        resolved_run_id,
                        ev.exchange,
                        ev.segment,
                        ev.instrument_key,
                        ev.trading_symbol,
                        ev.interval,
                        ev.bar_start_utc,
                        ev.bar_end_utc,
                        ev.signal_timestamp_utc,
                        ev.data_watermark_utc,
                        ev.exchange_local_date,
                        ev.exchange_local_time,
                        ev.action,
                        ev.lifecycle_state,
                        1 if ev.informational_only else 0,
                        1 if ev.long_only_cash_mode else 0,
                        1 if ev.is_closed_bar_immutable else 0,
                        ev.rule_id,
                        ev.rule_version,
                        ev.rule_approval_status,
                        ev.signal_schema_version,
                        ev.signal_engine_version,
                        ev.firewall_policy_version,
                        ev.config_hash,
                        1 if ev.firewall_passed else 0,
                        _canonical_json(list(ev.reason_codes)),
                        _canonical_json(payload_dict["input_features"]),
                        _canonical_json([c.to_dict() for c in ev.invalidation_conditions]),
                        ev.expires_after_bars,
                        ev.expires_after_bar_start_utc,
                        _canonical_json(ev.confidence.to_dict()),
                        _canonical_json(ev.explanation.to_dict()),
                        ev.input_dataset_fingerprint,
                        ev.supersedes_signal_id,
                        ev.active_setup_signal_id,
                        payload_json,
                    ),
                )
                inserted += 1

            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise

        return SignalAppendSummary(
            run_id=resolved_run_id,
            replay_digest=computed_digest,
            inserted_events=inserted,
            duplicate_events=duplicates,
            dry_run=False,
        )

    def get_event_payload(self, signal_id: str) -> dict[str, object] | None:
        conn = self._connect()
        row = conn.execute(
            "SELECT canonical_payload_json FROM signal_events WHERE signal_id = ?",
            (signal_id,),
        ).fetchone()
        if row is None:
            return None
        loaded: dict[str, object] = json.loads(str(row["canonical_payload_json"]))
        return loaded

    def list_event_payloads(
        self,
        *,
        instrument_key: str | None = None,
        run_id: str | None = None,
    ) -> tuple[dict[str, object], ...]:
        conn = self._connect()
        if instrument_key is not None and run_id is not None:
            rows = conn.execute(
                "SELECT canonical_payload_json FROM signal_events "
                "WHERE instrument_key = ? AND run_id = ? ORDER BY seq ASC",
                (instrument_key, run_id),
            ).fetchall()
        elif instrument_key is not None:
            rows = conn.execute(
                "SELECT canonical_payload_json FROM signal_events "
                "WHERE instrument_key = ? ORDER BY seq ASC",
                (instrument_key,),
            ).fetchall()
        elif run_id is not None:
            rows = conn.execute(
                "SELECT canonical_payload_json FROM signal_events "
                "WHERE run_id = ? ORDER BY seq ASC",
                (run_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT canonical_payload_json FROM signal_events ORDER BY seq ASC"
            ).fetchall()
        return tuple(json.loads(str(r["canonical_payload_json"])) for r in rows)

    def verify_integrity(self) -> tuple[int, int]:
        """Recompute every stored event's ``signal_id``; return ``(count, mismatches)``."""
        conn = self._connect()
        rows = conn.execute(
            "SELECT signal_id, canonical_payload_json FROM signal_events ORDER BY seq ASC"
        ).fetchall()
        mismatches = 0
        for row in rows:
            stored_id = str(row["signal_id"])
            payload: dict[str, object] = json.loads(str(row["canonical_payload_json"]))
            if payload.pop("signal_id", None) != stored_id:
                mismatches += 1
                continue
            if compute_signal_id(payload) != stored_id:
                mismatches += 1
        return len(rows), mismatches
