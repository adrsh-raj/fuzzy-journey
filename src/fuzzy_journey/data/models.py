"""Immutable Phase 1 data models for instruments, candles, providers, and manifests."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime


@dataclass(frozen=True)
class InstrumentRecord:
    """Normalized NSE cash-equity instrument record from a BOD instrument master."""

    trading_symbol: str
    name: str
    isin: str
    instrument_key: str
    exchange: str
    segment: str
    instrument_type: str
    tick_size: float | None
    lot_size: int | None
    exchange_token: str | None
    source: str
    downloaded_at: str
    cas_eligible: bool | None = None
    cas_eligible_status: str = "missing"  # "eligible" | "not_eligible" | "missing" | "malformed"

    def to_dict(self) -> dict[str, object]:
        """Serialize to a JSON-compatible dictionary."""
        return asdict(self)


@dataclass(frozen=True)
class CandleRecord:
    """Single parsed historical OHLCV candle (plus optional open interest)."""

    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int
    open_interest: int | None = None

    def to_dict(self) -> dict[str, object]:
        """Serialize to a JSON-compatible dictionary."""
        return {
            "timestamp": self.timestamp.isoformat(),
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "volume": self.volume,
            "open_interest": self.open_interest,
        }


@dataclass(frozen=True)
class InstrumentFetchResult:
    """Raw and parsed output from a provider instrument-master fetch."""

    instruments: tuple[InstrumentRecord, ...]
    raw_body: bytes
    http_status: int
    downloaded_at_utc: str
    source_url: str
    total_raw_records: int


@dataclass(frozen=True)
class HistoricalFetchResult:
    """Raw and parsed output from a provider historical candle fetch."""

    candles: tuple[CandleRecord, ...]
    raw_body: bytes
    http_status: int
    retrieved_at_utc: str
    endpoint_identifier: str
    instrument_key: str
    interval: str
    from_date: str
    to_date: str
    raw_timestamps: tuple[str, ...]


@dataclass(frozen=True)
class ProviderMetadata:
    """Non-secret provider contract metadata for manifests and documentation."""

    provider: str
    api_version: str
    base_url: str
    instruments_url: str
    historical_endpoint_template: str
    exchange_timezone: str
    minute_history_start: str
    max_range_note: str
    rate_limits: dict[str, int]
    corporate_action_adjustment_status: str

    def to_dict(self) -> dict[str, object]:
        """Serialize to a JSON-compatible dictionary."""
        return asdict(self)


@dataclass(frozen=True)
class ManifestRecord:
    """Reproducible provenance manifest for a fetched raw data artifact."""

    provider: str
    api_version: str
    endpoint_identifier: str
    instrument_key: str | None
    symbol: str | None
    interval: str | None
    from_date: str | None
    to_date: str | None
    retrieved_at_utc: str
    exchange_timezone: str
    record_count: int
    sha256: str
    schema_version: str
    corporate_action_adjustment_status: str
    provenance: str
    raw_file_path: str
    session_classification_version: str | None = None
    session_schedule_ids: tuple[str, ...] = ()
    session_schedule_sources: tuple[str, ...] = ()
    cas_eligible_at_retrieval: bool | None = None
    cas_eligible_status: str | None = None
    cas_eligible_as_of_date: str | None = None
    historical_cas_eligibility_status: str | None = None
    source_commit_sha: str | None = None

    def to_dict(self) -> dict[str, object]:
        """Serialize to a JSON-compatible dictionary (never contains credentials)."""
        payload = asdict(self)
        payload["session_schedule_ids"] = list(self.session_schedule_ids)
        payload["session_schedule_sources"] = list(self.session_schedule_sources)
        return payload
