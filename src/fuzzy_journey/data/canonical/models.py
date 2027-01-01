"""Immutable Phase 2 canonical candle, quarantine, manifest, and run-summary models."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import StrEnum

CANONICAL_SCHEMA_VERSION = "1.0"
DEFAULT_NORMALIZATION_VERSION = "1.0"
# Documented reviewable heuristic (aligned with NSE equity wide intrabar circuit bands).
# Never discards or alters rows; only attaches HIGH_INTRABAR_RANGE_OUTLIER for review.
DEFAULT_OUTLIER_MAX_BAR_RANGE_PCT = 0.20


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

    def canonical_values_tuple(
        self,
    ) -> tuple[
        float,
        float,
        float,
        float,
        int,
        int | None,
        str,
        str,
        str,
        str,
        str,
    ]:
        """Return comparison tuple used to distinguish unchanged replays from conflicts."""
        return (
            self.open,
            self.high,
            self.low,
            self.close,
            self.volume,
            self.open_interest,
            self.session_class,
            self.session_schedule_id,
            self.historical_cas_eligibility_status,
            self.exchange_local_date,
            self.exchange_local_time,
        )

    def to_dict(self) -> dict[str, object]:
        """Serialize to a deterministic JSON-compatible dictionary."""
        payload = asdict(self)
        payload["quality_flags"] = list(self.quality_flags)
        return payload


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
