"""Immutable Phase 1 data models for instruments, candles, providers, and manifests."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo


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
    # Official Upstox instrument docs do not specify tick_size units (rupees vs paise).
    # Preserve raw provider values and refuse implicit conversion/rounding while unconfirmed.
    tick_size_unit_status: str = "unconfirmed"  # "unconfirmed" | "verified"

    def to_dict(self) -> dict[str, object]:
        """Serialize to a JSON-compatible dictionary."""
        return asdict(self)


@dataclass(frozen=True)
class InstrumentIdentityChange:
    """Documented historical symbol, ISIN, or instrument-key transition record."""

    effective_date: date
    # "symbol_change"|"isin_change"|"instrument_key_change"|"merger"|"demerger"
    change_type: str
    previous_value: str
    new_value: str
    source: str
    source_sha256: str | None = None
    notes: str = ""

    def to_dict(self) -> dict[str, object]:
        """Serialize to a JSON-compatible dictionary."""
        return {
            "effective_date": self.effective_date.isoformat(),
            "change_type": self.change_type,
            "previous_value": self.previous_value,
            "new_value": self.new_value,
            "source": self.source,
            "source_sha256": self.source_sha256,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class InstrumentLifecycle:
    """Evidenced listing/delisting active-life metadata for one NSE_EQ instrument.

    Today's BOD instrument master snapshot does NOT prove historical universe
    membership. Set ``verified=True`` only when listing/delisting boundaries are
    backed by authoritative exchange/issuer evidence.
    """

    instrument_key: str
    listing_date: date | None = None
    delisting_date: date | None = None
    verified: bool = False
    source: str | None = None
    source_sha256: str | None = None
    retrieved_at_utc: str | None = None
    identity_changes: tuple[InstrumentIdentityChange, ...] = ()
    notes: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.verified, bool):
            raise TypeError("InstrumentLifecycle.verified must be an actual bool.")
        if (
            self.listing_date is not None
            and self.delisting_date is not None
            and self.delisting_date < self.listing_date
        ):
            raise ValueError("delisting_date cannot precede listing_date.")
        if self.verified and (not self.source or not self.source.strip()):
            raise ValueError("Verified InstrumentLifecycle requires a non-empty source reference.")

    @property
    def has_verified_provenance(self) -> bool:
        """Whether lifecycle claims have a source digest and timezone-aware retrieval cut-off."""
        if not self.verified or not self.source or not self.source.strip():
            return False
        digest = self.source_sha256
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(ch not in "0123456789abcdef" for ch in digest)
        ):
            return False
        raw_retrieved_at = self.retrieved_at_utc
        if raw_retrieved_at is None or not raw_retrieved_at.strip():
            return False
        try:
            normalized = raw_retrieved_at.strip()
            if normalized.endswith("Z"):
                normalized = normalized[:-1] + "+00:00"
            retrieved = datetime.fromisoformat(normalized)
        except (ValueError, TypeError):
            return False
        utc_offset = retrieved.utcoffset()
        return (
            retrieved.tzinfo is not None
            and utc_offset is not None
            and utc_offset.total_seconds() == 0
        )

    def is_active_on(self, trading_date: date) -> bool | None:
        """Return activity only where verified lifecycle evidence covers the date.

        A delisting date alone cannot establish how early an instrument was listed.
        Absence of a delisting date only supports activity through the evidence
        retrieval cut-off; later dates remain unassessed.
        """
        if not self.has_verified_provenance:
            return None
        if self.delisting_date is not None and trading_date > self.delisting_date:
            return False
        if self.listing_date is None:
            return None
        if trading_date < self.listing_date:
            return False
        raw_retrieved_at = self.retrieved_at_utc
        if raw_retrieved_at is None:
            return None
        normalized = raw_retrieved_at.strip()
        if normalized.endswith("Z"):
            normalized = normalized[:-1] + "+00:00"
        retrieved = datetime.fromisoformat(normalized)
        evidence_through = retrieved.astimezone(ZoneInfo("Asia/Kolkata")).date()
        if trading_date > evidence_through:
            return None
        return True

    def to_dict(self) -> dict[str, object]:
        """Serialize to a JSON-compatible dictionary."""
        return {
            "instrument_key": self.instrument_key,
            "listing_date": self.listing_date.isoformat() if self.listing_date else None,
            "delisting_date": self.delisting_date.isoformat() if self.delisting_date else None,
            "verified": self.verified,
            "source": self.source,
            "source_sha256": self.source_sha256,
            "retrieved_at_utc": self.retrieved_at_utc,
            "identity_changes": [c.to_dict() for c in self.identity_changes],
            "notes": self.notes,
        }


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


INDEX_VOLUME_OMITTED = "OMITTED_OR_NULL"
INDEX_VOLUME_PROVIDER_ZERO_PLACEHOLDER = "PROVIDER_ZERO_PLACEHOLDER_NOT_APPLICABLE"
INDEX_VOLUME_OBSERVED_POSITIVE = "OBSERVED_NONZERO"


@dataclass(frozen=True)
class IndexInstrumentRecord:
    """Typed NSE index instrument record from an official BOD master.

    Intentionally omits equity-only fields (``isin``, ``tick_size``, ``lot_size``,
    ``cas_eligible``). Upstox includes ``cas_eligible`` on index rows, which is
    ignored rather than propagated into index semantics.
    """

    trading_symbol: str
    name: str
    instrument_key: str
    exchange: str
    segment: str
    instrument_type: str
    exchange_token: str | None
    source: str
    downloaded_at: str

    def __post_init__(self) -> None:
        if self.exchange != "NSE":
            raise ValueError(f"IndexInstrumentRecord.exchange must be 'NSE' ({self.exchange!r}).")
        if self.segment != "NSE_INDEX":
            raise ValueError(
                f"IndexInstrumentRecord.segment must be 'NSE_INDEX' ({self.segment!r})."
            )
        if self.instrument_type != "INDEX":
            raise ValueError(
                f"IndexInstrumentRecord.instrument_type must be 'INDEX' ({self.instrument_type!r})."
            )
        if not self.instrument_key.startswith("NSE_INDEX|") or len(self.instrument_key) <= 10:
            raise ValueError(
                f"IndexInstrumentRecord.instrument_key invalid: {self.instrument_key!r}."
            )

    def to_dict(self) -> dict[str, object]:
        """Serialize to a JSON-compatible dictionary."""
        return asdict(self)


@dataclass(frozen=True)
class IndexDefinition:
    """Static definition & provenance identity for a tracked price index."""

    index_symbol: str
    instrument_key: str
    trading_symbol: str
    name: str
    exchange: str
    segment: str
    instrument_type: str
    exchange_token: str | None
    methodology: str
    launch_date: date
    base_date: date
    base_value: float
    rebalancing_frequency: str
    factsheet_source_ref: str
    dissemination_notes: str = ""

    def to_dict(self) -> dict[str, object]:
        """Serialize to a JSON-compatible dictionary."""
        return {
            "index_symbol": self.index_symbol,
            "instrument_key": self.instrument_key,
            "trading_symbol": self.trading_symbol,
            "name": self.name,
            "exchange": self.exchange,
            "segment": self.segment,
            "instrument_type": self.instrument_type,
            "exchange_token": self.exchange_token,
            "methodology": self.methodology,
            "launch_date": self.launch_date.isoformat(),
            "base_date": self.base_date.isoformat(),
            "base_value": self.base_value,
            "rebalancing_frequency": self.rebalancing_frequency,
            "factsheet_source_ref": self.factsheet_source_ref,
            "dissemination_notes": self.dissemination_notes,
        }


@dataclass(frozen=True)
class IndexCandleRecord:
    """Single parsed 5-minute index price bar with nullable volume and OI.

    Never fabricates ``volume=0`` as observed share volume: provider zero
    placeholders on index feeds are normalized to ``None`` with explicit
    ``volume_availability = INDEX_VOLUME_PROVIDER_ZERO_PLACEHOLDER``.
    """

    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int | None
    open_interest: int | None
    volume_availability: str
    oi_availability: str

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
            "volume_availability": self.volume_availability,
            "oi_availability": self.oi_availability,
        }


@dataclass(frozen=True)
class IndexInstrumentFetchResult:
    """Raw and parsed output from a provider index-master fetch."""

    instruments: tuple[IndexInstrumentRecord, ...]
    raw_body: bytes
    http_status: int
    downloaded_at_utc: str
    source_url: str
    total_raw_records: int


@dataclass(frozen=True)
class IndexHistoricalFetchResult:
    """Raw and parsed output from a provider historical index-candle fetch."""

    candles: tuple[IndexCandleRecord, ...]
    raw_body: bytes
    http_status: int
    retrieved_at_utc: str
    endpoint_identifier: str
    instrument_key: str
    interval: str
    from_date: str
    to_date: str
    raw_timestamps: tuple[str, ...]
