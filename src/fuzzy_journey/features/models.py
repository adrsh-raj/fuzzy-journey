"""Immutable Phase 3 feature records, gap descriptors, and batch summaries."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal

from fuzzy_journey.features.config import FeatureConfig

REQUIRED_EXCHANGE = "NSE"
REQUIRED_SEGMENT = "NSE_EQ"
REQUIRED_INTERVAL = "5m"
CONTINUOUS_SESSION_CLASS = "continuous"

CORPORATE_ACTION_WARNING = "CORPORATE_ACTION_ADJUSTMENT_UNCONFIRMED"
INTRADAY_GAP_WARNING = "INTRADAY_GAP_PRECEDING"
SESSION_VWAP_PROXY_WARNING = "SESSION_VWAP_PROXY_OHLCV_ONLY"

EmaAlignment = Literal["UP", "DOWN", "MIXED"]
VolatilityRegime = Literal["LOW", "NORMAL", "HIGH"]


class FeatureInputError(ValueError):
    """Raised when input candles or ordering violate Phase 3 feature-engine contracts."""


def _freeze_int_float_mapping(
    mapping: Mapping[int, float | None],
    name: str,
) -> MappingProxyType[int, float | None]:
    copied: dict[int, float | None] = {}
    for key, value in mapping.items():
        if isinstance(key, bool) or not isinstance(key, int) or key <= 0:
            raise ValueError(f"{name} key must be a positive int (got {key!r}).")
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))):
            raise TypeError(
                f"{name} value for period {key} must be float | None (got {type(value).__name__})."
            )
        copied[key] = float(value) if value is not None else None
    return MappingProxyType(copied)


@dataclass(frozen=True)
class IntradayGap:
    """Observed missing time range between consecutive continuous bars on the same date."""

    exchange_local_date: str
    previous_bar_end_utc: str
    next_bar_start_utc: str
    missing_minutes: int
    missing_bar_count: int | None

    def to_dict(self) -> dict[str, object]:
        """Serialize to a deterministic JSON-compatible dictionary."""
        return {
            "exchange_local_date": self.exchange_local_date,
            "previous_bar_end_utc": self.previous_bar_end_utc,
            "next_bar_start_utc": self.next_bar_start_utc,
            "missing_minutes": self.missing_minutes,
            "missing_bar_count": self.missing_bar_count,
        }


@dataclass(frozen=True)
class FeatureRecord:
    """Immutable, versioned technical feature snapshot for one completed 5m continuous bar.

    All indicator values on this record use only candles with ``bar_start_utc`` <= this
    candle's ``bar_start_utc`` and become available at ``available_at_utc`` (which equals
    ``bar_end_utc``). ``session_vwap_proxy`` is an OHLCV-derived typical-price proxy, not
    exact transaction-level VWAP. Descriptive regime fields are **not** trading signals.
    """

    # Instrument & timing provenance
    exchange: str
    segment: str
    instrument_key: str
    trading_symbol: str | None
    interval: str
    bar_start_utc: str
    bar_end_utc: str
    available_at_utc: str
    exchange_local_date: str
    exchange_local_time: str
    session_class: str
    session_classification_version: str
    session_schedule_id: str
    historical_cas_eligibility_status: str
    provider: str
    source_raw_sha256: str
    source_record_index: int
    normalization_version: str
    canonical_schema_version: str
    corporate_action_adjustment_status: str

    # Feature engine versioning
    feature_schema_version: str
    feature_engine_version: str

    # Indicator outputs (None during warm-up or when undefined)
    rsi: float | None
    atr: float | None
    session_vwap_proxy: float | None
    volume_sma: float | None
    relative_volume: float | None
    realized_volatility: float | None
    ema_alignment: EmaAlignment | None
    atr_normalized_ema_spread: float | None
    volatility_regime: VolatilityRegime | None

    # Gap & data-quality propagation
    preceding_intraday_gap: bool = False
    input_quality_flags: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    # Multi-period immutable mappings
    ema_by_period: Mapping[int, float | None] = field(default_factory=lambda: MappingProxyType({}))
    pct_returns: Mapping[int, float | None] = field(default_factory=lambda: MappingProxyType({}))
    log_returns: Mapping[int, float | None] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if self.available_at_utc != self.bar_end_utc:
            raise ValueError(
                "available_at_utc must equal bar_end_utc "
                f"(got available_at_utc={self.available_at_utc!r}, "
                f"bar_end_utc={self.bar_end_utc!r})."
            )
        object.__setattr__(
            self,
            "ema_by_period",
            _freeze_int_float_mapping(self.ema_by_period, "ema_by_period"),
        )
        object.__setattr__(
            self,
            "pct_returns",
            _freeze_int_float_mapping(self.pct_returns, "pct_returns"),
        )
        object.__setattr__(
            self,
            "log_returns",
            _freeze_int_float_mapping(self.log_returns, "log_returns"),
        )
        object.__setattr__(self, "input_quality_flags", tuple(self.input_quality_flags))
        object.__setattr__(self, "warnings", tuple(self.warnings))

    def to_dict(self) -> dict[str, object]:
        """Serialize to a deterministic JSON-compatible dictionary."""
        return {
            "exchange": self.exchange,
            "segment": self.segment,
            "instrument_key": self.instrument_key,
            "trading_symbol": self.trading_symbol,
            "interval": self.interval,
            "bar_start_utc": self.bar_start_utc,
            "bar_end_utc": self.bar_end_utc,
            "available_at_utc": self.available_at_utc,
            "exchange_local_date": self.exchange_local_date,
            "exchange_local_time": self.exchange_local_time,
            "session_class": self.session_class,
            "session_classification_version": self.session_classification_version,
            "session_schedule_id": self.session_schedule_id,
            "historical_cas_eligibility_status": self.historical_cas_eligibility_status,
            "provider": self.provider,
            "source_raw_sha256": self.source_raw_sha256,
            "source_record_index": self.source_record_index,
            "normalization_version": self.normalization_version,
            "canonical_schema_version": self.canonical_schema_version,
            "corporate_action_adjustment_status": self.corporate_action_adjustment_status,
            "feature_schema_version": self.feature_schema_version,
            "feature_engine_version": self.feature_engine_version,
            "ema_by_period": {str(k): v for k, v in sorted(self.ema_by_period.items())},
            "rsi": self.rsi,
            "atr": self.atr,
            "session_vwap_proxy": self.session_vwap_proxy,
            "volume_sma": self.volume_sma,
            "relative_volume": self.relative_volume,
            "pct_returns": {str(k): v for k, v in sorted(self.pct_returns.items())},
            "log_returns": {str(k): v for k, v in sorted(self.log_returns.items())},
            "realized_volatility": self.realized_volatility,
            "ema_alignment": self.ema_alignment,
            "atr_normalized_ema_spread": self.atr_normalized_ema_spread,
            "volatility_regime": self.volatility_regime,
            "preceding_intraday_gap": self.preceding_intraday_gap,
            "input_quality_flags": list(self.input_quality_flags),
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class FeatureBatchSummary:
    """Auditable summary of a deterministic feature-computation batch."""

    instrument_key: str | None
    input_count: int
    output_count: int
    intraday_gap_count: int
    intraday_gaps: tuple[IntradayGap, ...]
    corporate_action_adjustment_status: str | None
    normalization_version: str | None
    feature_schema_version: str
    feature_engine_version: str
    config: FeatureConfig
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        """Serialize to a deterministic JSON-compatible dictionary."""
        return {
            "instrument_key": self.instrument_key,
            "input_count": self.input_count,
            "output_count": self.output_count,
            "intraday_gap_count": self.intraday_gap_count,
            "intraday_gaps": [gap.to_dict() for gap in self.intraday_gaps],
            "corporate_action_adjustment_status": self.corporate_action_adjustment_status,
            "normalization_version": self.normalization_version,
            "feature_schema_version": self.feature_schema_version,
            "feature_engine_version": self.feature_engine_version,
            "config": self.config.to_dict(),
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class FeatureBatchResult:
    """Complete output of one causal feature-engine computation."""

    records: tuple[FeatureRecord, ...]
    summary: FeatureBatchSummary
