"""Immutable Phase 2 canonical candle, quarantine, manifest, and run-summary models."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from types import MappingProxyType

CANONICAL_SCHEMA_VERSION = "1.0"
DEFAULT_NORMALIZATION_VERSION = "1.0"
MANIFEST_DIGEST_VERSION = "1.0"
# Honest trust-level labels (see ADR 0002):
# Detached SHA-256 sidecars detect accidental or one-sided edits ONLY. They are NOT
# digital signatures and must never be labeled AUTHENTICATED without an external trusted key.
MANIFEST_TRUST_TAMPER_EVIDENT = "TAMPER_EVIDENT_ONLY"
MANIFEST_TRUST_UNSIGNED_LEGACY = "UNSIGNED_LEGACY"
# Documented reviewable heuristic (aligned with NSE equity wide intrabar circuit bands).
# Never discards or alters rows; only attaches HIGH_INTRABAR_RANGE_OUTLIER for review.
DEFAULT_OUTLIER_MAX_BAR_RANGE_PCT = 0.20

# Operational execution timestamp intentionally excluded from replay equivalence so
# re-running identical data later does not raise a spurious conflict.
REPLAY_EQUIVALENCE_EXCLUDED_FIELDS: tuple[str, ...] = (
    "ingested_at_utc",
    "original_source_timestamp",
    "source_raw_sha256",
    "source_record_index",
    "trading_symbol",
    "cas_eligible_status",
)


class RowOutcome(StrEnum):
    """Deterministic row-level outcome for every normalized source record."""

    ACCEPTED = "accepted"
    QUARANTINED = "quarantined"
    DUPLICATE_UNCHANGED = "duplicate_unchanged"
    SOURCE_CONFLICT = "source_conflict"


@dataclass(frozen=True)
class CanonicalCandle:
    """Versioned canonical 5-minute NSE cash-equity OHLCV candle (Phase 2)."""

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
    volume: int
    open_interest: int | None
    session_class: str
    session_classification_version: str
    session_schedule_id: str
    cas_eligible_status: str
    historical_cas_eligibility_status: str
    provider: str
    source_raw_sha256: str
    source_record_index: int
    ingested_at_utc: str
    corporate_action_adjustment_status: str
    normalization_version: str
    schema_version: str = CANONICAL_SCHEMA_VERSION
    quality_flags: tuple[str, ...] = ()

    def replay_equivalence_map(self) -> dict[str, object]:
        """Return canonical market-observation fields used for replay equivalence.

        Delivery-specific evidence (``source_raw_sha256``, ``source_record_index``,
        ``original_source_timestamp``, and ``trading_symbol``) is intentionally
        excluded and retained separately in ``canonical_observations``. The current
        BOD ``cas_eligible_status`` is retrieval-time instrument metadata, not a
        historical candle attribute, so it is excluded from market-observation identity.
        The operational ``ingested_at_utc`` timestamp is also excluded.
        """
        return {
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
            "session_class": self.session_class,
            "session_classification_version": self.session_classification_version,
            "session_schedule_id": self.session_schedule_id,
            # Current BOD eligibility is delivery-time metadata, not historical bar identity.
            "historical_cas_eligibility_status": self.historical_cas_eligibility_status,
            "provider": self.provider,
            "corporate_action_adjustment_status": self.corporate_action_adjustment_status,
            "normalization_version": self.normalization_version,
            "schema_version": self.schema_version,
            # Exclude delivery-offset formatting flag so identical UTC instants delivered
            # with different timezone offsets (+05:30 vs Z) are semantic duplicates (F5).
            "quality_flags": tuple(
                sorted(f for f in set(self.quality_flags) if f != "NON_EXCHANGE_SOURCE_OFFSET")
            ),
        }

    def to_dict(self) -> dict[str, object]:
        """Serialize to a deterministic JSON-compatible dictionary."""
        payload = asdict(self)
        payload["quality_flags"] = list(self.quality_flags)
        return payload


def diff_canonical_fields(
    existing: Mapping[str, object],
    incoming: Mapping[str, object],
    *,
    ignore_fields: Iterable[str] = (),
) -> tuple[str, ...]:
    """Return sorted field names where two replay-equivalence maps differ."""
    ignored = set(ignore_fields)
    all_keys = (set(existing) | set(incoming)) - ignored
    return tuple(sorted(key for key in all_keys if existing.get(key) != incoming.get(key)))


@dataclass(frozen=True)
class QuarantineRecord:
    """Preserved evidence record for an invalid, unconfirmed, or conflicting source row."""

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
    session_class: str | None
    session_classification_version: str | None
    session_schedule_id: str | None
    cas_eligible_status: str | None
    historical_cas_eligibility_status: str | None
    corporate_action_adjustment_status: str
    outcome: str  # RowOutcome.QUARANTINED or RowOutcome.SOURCE_CONFLICT
    reason_codes: tuple[str, ...]
    validation_messages: tuple[str, ...]
    raw_payload_json: str
    ingested_at_utc: str
    source_raw_file_path: str | None = None
    source_manifest_file_path: str | None = None

    def to_dict(self) -> dict[str, object]:
        """Serialize to a deterministic JSON-compatible dictionary."""
        payload = asdict(self)
        payload["reason_codes"] = list(self.reason_codes)
        payload["validation_messages"] = list(self.validation_messages)
        return payload


@dataclass(frozen=True)
class SourceManifestRef:
    """Validated Phase 1 historical manifest reference (relative paths only)."""

    provider: str
    api_version: str
    endpoint_identifier: str
    instrument_key: str
    trading_symbol: str | None
    interval: str
    from_date: str | None
    to_date: str | None
    exchange_timezone: str
    record_count: int
    raw_file_path: str
    manifest_file_path: str
    raw_sha256: str
    corporate_action_adjustment_status: str
    cas_eligible_at_retrieval: bool | None
    cas_eligible_status: str
    cas_eligible_as_of_date: str | None
    provenance: str
    retrieved_at_utc: str
    isin: str | None = None
    schema_version: str = "1.0"
    manifest_semantic_sha256: str = ""
    manifest_digest_version: str = MANIFEST_DIGEST_VERSION
    integrity_status: str = MANIFEST_TRUST_TAMPER_EVIDENT


@dataclass(frozen=True)
class CanonicalObservationRecord:
    """Append-only source delivery provenance linked to one canonical candle."""

    observation_id: int
    canonical_candle_id: int
    provider: str
    source_raw_sha256: str
    source_record_index: int
    original_source_timestamp: str
    trading_symbol: str | None
    raw_file_path: str
    manifest_file_path: str
    retrieved_at_utc: str
    delivery_classification: str
    from_date: str | None = None
    to_date: str | None = None

    def to_dict(self) -> dict[str, object]:
        """Serialize to a deterministic JSON-compatible dictionary."""
        return asdict(self)


@dataclass(frozen=True)
class ObservationRevisionRecord:
    """Append-only changed-value vendor delivery linked to the preserved canonical row."""

    revision_id: int
    canonical_candle_id: int
    prior_source_raw_sha256: str
    prior_source_record_index: int
    incoming_source_raw_sha256: str
    incoming_source_record_index: int
    provider: str
    instrument_key: str
    interval: str
    bar_start_utc: str
    normalization_version: str
    classification: str
    changed_fields: tuple[str, ...]
    raw_payload_json: str
    raw_file_path: str
    manifest_file_path: str
    from_date: str | None
    to_date: str | None
    retrieved_at_utc: str
    ingested_at_utc: str

    def to_dict(self) -> dict[str, object]:
        """Serialize to a deterministic JSON-compatible dictionary."""
        payload = asdict(self)
        payload["changed_fields"] = list(self.changed_fields)
        return payload


@dataclass(frozen=True)
class NormalizationBatch:
    """Deterministic in-memory result produced before atomic persistence."""

    source: SourceManifestRef
    schema_version: str
    normalization_version: str
    session_classification_version: str
    session_schedule_ids: tuple[str, ...]
    session_schedule_sources: tuple[str, ...]
    historical_cas_eligibility_status: str
    ingested_at_utc: str
    outlier_max_bar_range_pct: float
    total_input_records: int
    accepted_candles: tuple[CanonicalCandle, ...]
    quarantine_records: tuple[QuarantineRecord, ...]
    in_batch_duplicates_unchanged: int
    in_batch_source_conflicts: int
    zero_volume_accepted: int
    outlier_flagged_accepted: int
    continuous_accepted: int
    closing_auction_accepted: int
    missing_continuous_intervals: tuple[str, ...]
    missing_closing_auction_intervals: tuple[str, ...]
    missing_trading_dates: tuple[str, ...]
    coverage_status: str
    warnings: tuple[str, ...]
    raw_payload_by_index: Mapping[int, str] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        copied: dict[int, str] = {}
        for key, value in self.raw_payload_by_index.items():
            if isinstance(key, bool) or not isinstance(key, int) or key < 0:
                raise ValueError(
                    f"raw_payload_by_index key must be a non-negative int (got {key!r})."
                )
            if not isinstance(value, str):
                raise TypeError(
                    f"raw_payload_by_index value for index {key} must be str "
                    f"(got {type(value).__name__})."
                )
            copied[key] = value
        object.__setattr__(self, "raw_payload_by_index", MappingProxyType(copied))


@dataclass(frozen=True)
class IngestionRunSummary:
    """Reproducible manifest and audit summary for one canonical ingestion run."""

    run_id: str
    run_key: str
    status: str  # "COMPLETED", "COMPLETED_WITH_QUARANTINE", "DRY_RUN", or "FAILED"
    dry_run: bool
    database_modified: bool
    provider: str
    instrument_key: str
    trading_symbol: str | None
    interval: str
    from_date: str | None
    to_date: str | None
    raw_file_path: str
    manifest_file_path: str
    source_raw_sha256: str
    corporate_action_adjustment_status: str
    schema_version: str
    normalization_version: str
    session_classification_version: str
    session_schedule_ids: tuple[str, ...]
    session_schedule_sources: tuple[str, ...]
    cas_eligible_status: str
    historical_cas_eligibility_status: str
    outlier_max_bar_range_pct: float
    ingested_at_utc: str
    total_input_records: int
    accepted_inserted: int
    duplicate_unchanged: int
    quarantined: int
    source_conflicts: int
    zero_volume_accepted: int
    outlier_flagged_accepted: int
    continuous_accepted: int
    closing_auction_accepted: int
    missing_continuous_intervals: tuple[str, ...]
    missing_closing_auction_intervals: tuple[str, ...]
    missing_trading_dates: tuple[str, ...]
    coverage_status: str
    warnings: tuple[str, ...]
    provenance: str
    source_commit_sha: str | None = None
    failure_reason: str | None = None

    def to_dict(self) -> dict[str, object]:
        """Serialize to a deterministic JSON-compatible dictionary (no local absolute paths)."""
        payload = asdict(self)
        payload["session_schedule_ids"] = list(self.session_schedule_ids)
        payload["session_schedule_sources"] = list(self.session_schedule_sources)
        payload["missing_continuous_intervals"] = list(self.missing_continuous_intervals)
        payload["missing_closing_auction_intervals"] = list(self.missing_closing_auction_intervals)
        payload["missing_trading_dates"] = list(self.missing_trading_dates)
        payload["warnings"] = list(self.warnings)
        return payload
