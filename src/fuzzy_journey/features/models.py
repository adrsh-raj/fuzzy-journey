"""Immutable Phase 3.1 feature records, lineage, completeness, and batch summaries."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal, TypeVar

from fuzzy_journey.features.config import (
    BURN_IN_POLICY_VERSION,
    CONFIG_HASH_VERSION,
    FEATURE_ENGINE_VERSION,
    FEATURE_SCHEMA_VERSION,
    SERIES_DIGEST_VERSION,
    FeatureConfig,
)

REQUIRED_EXCHANGE = "NSE"
REQUIRED_SEGMENT = "NSE_EQ"
REQUIRED_INTERVAL = "5m"
CONTINUOUS_SESSION_CLASS = "continuous"

CORPORATE_ACTION_WARNING = "CORPORATE_ACTION_ADJUSTMENT_UNCONFIRMED"
INTRADAY_GAP_WARNING = "INTRADAY_GAP_PRECEDING"
SESSION_VWAP_PROXY_WARNING = "SESSION_VWAP_PROXY_OHLCV_ONLY"
SESSION_VWAP_PROXY_PARTIAL_WARNING = "SESSION_VWAP_PROXY_PARTIAL_SESSION"
SERIES_BURN_IN_INCOMPLETE_WARNING = "SERIES_BURN_IN_INCOMPLETE"
CALENDAR_NOT_ASSESSED_WARNING = "CALENDAR_VALIDATION_NOT_ASSESSED"
COMPLETENESS_BOUNDARY_WARNING = "COMPLETENESS_BOUNDARY_NOT_SPECIFIED"
MISSING_SESSION_WARNING = "MISSING_EXPECTED_TRADING_SESSION"

EmaAlignment = Literal["UP", "DOWN", "MIXED"]
VolatilityRegime = Literal["LOW", "NORMAL", "HIGH"]
BurnInStatus = Literal["BURNING_IN", "READY"]
CalendarValidationStatus = Literal["VALIDATED", "NOT_ASSESSED"]
VwapCompletenessSoFar = Literal["COMPLETE_SO_FAR", "PARTIAL_SO_FAR"]
CompletenessBoundaryMode = Literal["AS_OF_UTC", "DECLARED_HISTORICAL_COMPLETE", "UNSPECIFIED"]

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_T = TypeVar("_T")


def _copy_typed_tuple(value: object, element_type: type[_T], name: str) -> tuple[_T, ...]:
    """Defensively copy a non-string sequence of ``element_type`` into an immutable tuple."""
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Sequence):
        raise TypeError(
            f"{name} must be a tuple or sequence of {element_type.__name__} "
            f"(got {type(value).__name__})."
        )
    copied: list[_T] = []
    for idx, item in enumerate(value):
        if not isinstance(item, element_type):
            raise TypeError(
                f"{name}[{idx}] must be {element_type.__name__} (got {type(item).__name__})."
            )
        copied.append(item)
    return tuple(copied)


def _require_sha256_hex(value: object, name: str) -> str:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a 64-character lowercase hex SHA-256 digest.")
    return value


def _require_non_negative_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer (got {value!r}).")
    return value


def _require_positive_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer (got {value!r}).")
    return value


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
        if value is not None and not math.isfinite(float(value)):
            raise ValueError(f"{name} value for period {key} must be finite.")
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
class SessionCompleteness:
    """Expected-slot completeness breakdown for one exchange-local trading date."""

    exchange_local_date: str
    schedule_id: str | None
    schedule_version: str | None
    expected_slot_count: int | None
    observed_slot_count: int
    missing_opening_slots: tuple[str, ...]
    missing_interior_slots: tuple[str, ...]
    missing_closing_slots: tuple[str, ...]
    future_pending_slots: tuple[str, ...]
    quarantined_or_unclassified_slots: tuple[str, ...]
    status: str

    def __post_init__(self) -> None:
        if self.expected_slot_count is not None:
            _require_non_negative_int(self.expected_slot_count, "expected_slot_count")
        _require_non_negative_int(self.observed_slot_count, "observed_slot_count")
        for field_name in (
            "missing_opening_slots",
            "missing_interior_slots",
            "missing_closing_slots",
            "future_pending_slots",
            "quarantined_or_unclassified_slots",
        ):
            frozen = _copy_typed_tuple(getattr(self, field_name), str, field_name)
            object.__setattr__(self, field_name, frozen)

    def to_dict(self) -> dict[str, object]:
        """Serialize to a deterministic JSON-compatible dictionary."""
        return {
            "exchange_local_date": self.exchange_local_date,
            "schedule_id": self.schedule_id,
            "schedule_version": self.schedule_version,
            "expected_slot_count": self.expected_slot_count,
            "observed_slot_count": self.observed_slot_count,
            "missing_opening_slots": list(self.missing_opening_slots),
            "missing_interior_slots": list(self.missing_interior_slots),
            "missing_closing_slots": list(self.missing_closing_slots),
            "future_pending_slots": list(self.future_pending_slots),
            "quarantined_or_unclassified_slots": list(self.quarantined_or_unclassified_slots),
            "status": self.status,
        }


@dataclass(frozen=True)
class SessionCompletenessReport:
    """Batch-level completeness summary covering expected sessions and partial-day gaps."""

    status: str
    calendar_validation_status: CalendarValidationStatus
    completeness_boundary_mode: CompletenessBoundaryMode
    expected_from_date: str | None
    expected_to_date: str | None
    session_complete_as_of_utc: str | None
    missing_trading_dates: tuple[str, ...]
    sessions: tuple[SessionCompleteness, ...]

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "missing_trading_dates",
            _copy_typed_tuple(self.missing_trading_dates, str, "missing_trading_dates"),
        )
        object.__setattr__(
            self,
            "sessions",
            _copy_typed_tuple(self.sessions, SessionCompleteness, "sessions"),
        )

    def to_dict(self) -> dict[str, object]:
        """Serialize to a deterministic JSON-compatible dictionary."""
        return {
            "status": self.status,
            "calendar_validation_status": self.calendar_validation_status,
            "completeness_boundary_mode": self.completeness_boundary_mode,
            "expected_from_date": self.expected_from_date,
            "expected_to_date": self.expected_to_date,
            "session_complete_as_of_utc": self.session_complete_as_of_utc,
            "missing_trading_dates": list(self.missing_trading_dates),
            "sessions": [s.to_dict() for s in self.sessions],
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

    # Controlled feature engine versioning & config hash (F4)
    feature_schema_version: str
    feature_engine_version: str
    config_hash_version: str
    config_hash: str

    # Series lineage & burn-in provenance (F1)
    series_id: str
    series_start_utc: str
    series_bar_count: int
    series_input_digest: str
    series_digest_version: str
    vwap_session_start_utc: str
    vwap_session_bar_count: int
    burn_in_policy_version: str
    burn_in_min_bars: int
    burn_in_ready: bool
    burn_in_status: BurnInStatus

    # Causal session validation & VWAP completeness up to this bar (F2/F3)
    calendar_validation_status: CalendarValidationStatus
    vwap_session_opening_gap: bool
    vwap_session_missing_slots_so_far: int
    vwap_session_completeness_so_far: VwapCompletenessSoFar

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
    volatility_regime_intraday: VolatilityRegime | None
    # Separately versioned total-vs-intraday risk and same-slot volume outputs (F8/F9).
    overnight_gap_return: float | None
    intraday_bar_log_return: float | None
    atr_intraday: float | None
    realized_volatility_intraday: float | None
    volume_same_slot_median: float | None
    relative_volume_same_slot: float | None

    # Gap & data-quality propagation
    preceding_intraday_gap: bool = False
    input_quality_flags: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    # Multi-period immutable mappings
    ema_by_period: Mapping[int, float | None] = field(default_factory=lambda: MappingProxyType({}))
    pct_returns: Mapping[int, float | None] = field(default_factory=lambda: MappingProxyType({}))
    log_returns: Mapping[int, float | None] = field(default_factory=lambda: MappingProxyType({}))
    # Explicit resolved price-basis label (Feature Schema v1.4).
    price_basis: str = "UNCONFIRMED"
    # Same-slot relative volume provenance & diagnostic (Feature Schema v1.5, F9).
    same_slot_identity: str | None = None
    same_slot_sample_count: int = 0
    same_slot_diagnostic: str | None = None

    def __post_init__(self) -> None:
        for field_name in (
            "rsi",
            "atr",
            "session_vwap_proxy",
            "volume_sma",
            "relative_volume",
            "realized_volatility",
            "atr_normalized_ema_spread",
            "overnight_gap_return",
            "intraday_bar_log_return",
            "atr_intraday",
            "realized_volatility_intraday",
            "volume_same_slot_median",
            "relative_volume_same_slot",
        ):
            value = getattr(self, field_name)
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
            ):
                raise ValueError(f"{field_name} must be a finite number or None.")
        for field_name in ("volatility_regime", "volatility_regime_intraday"):
            if getattr(self, field_name) not in (None, "LOW", "NORMAL", "HIGH"):
                raise ValueError(f"{field_name} must be LOW, NORMAL, HIGH, or None.")
        if self.available_at_utc != self.bar_end_utc:
            raise ValueError(
                "available_at_utc must equal bar_end_utc "
                f"(got available_at_utc={self.available_at_utc!r}, "
                f"bar_end_utc={self.bar_end_utc!r})."
            )
        if self.feature_schema_version != FEATURE_SCHEMA_VERSION:
            raise ValueError(
                f"feature_schema_version must match controlled constant "
                f"{FEATURE_SCHEMA_VERSION!r} (got {self.feature_schema_version!r})."
            )
        if self.feature_engine_version != FEATURE_ENGINE_VERSION:
            raise ValueError(
                f"feature_engine_version must match controlled constant "
                f"{FEATURE_ENGINE_VERSION!r} (got {self.feature_engine_version!r})."
            )
        if self.config_hash_version != CONFIG_HASH_VERSION:
            raise ValueError(
                f"config_hash_version must match controlled constant "
                f"{CONFIG_HASH_VERSION!r} (got {self.config_hash_version!r})."
            )
        if self.burn_in_policy_version != BURN_IN_POLICY_VERSION:
            raise ValueError(
                f"burn_in_policy_version must match controlled constant "
                f"{BURN_IN_POLICY_VERSION!r} (got {self.burn_in_policy_version!r})."
            )
        if self.series_digest_version != SERIES_DIGEST_VERSION:
            raise ValueError(
                f"series_digest_version must match controlled constant "
                f"{SERIES_DIGEST_VERSION!r} (got {self.series_digest_version!r})."
            )
        _require_sha256_hex(self.config_hash, "config_hash")
        _require_sha256_hex(self.series_input_digest, "series_input_digest")
        _require_sha256_hex(self.source_raw_sha256, "source_raw_sha256")
        if (
            isinstance(self.source_record_index, bool)
            or not isinstance(self.source_record_index, int)
            or self.source_record_index < 0
        ):
            raise ValueError("source_record_index must be a non-negative integer.")
        required_string_fields = (
            "provider",
            "normalization_version",
            "corporate_action_adjustment_status",
            "canonical_schema_version",
        )
        for field_name in required_string_fields:
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field_name} must be a non-empty string.")
        _require_positive_int(self.series_bar_count, "series_bar_count")
        _require_positive_int(self.vwap_session_bar_count, "vwap_session_bar_count")
        if self.vwap_session_bar_count > self.series_bar_count:
            raise ValueError(
                f"vwap_session_bar_count ({self.vwap_session_bar_count}) cannot exceed "
                f"series_bar_count ({self.series_bar_count})."
            )
        _require_positive_int(self.burn_in_min_bars, "burn_in_min_bars")
        if not isinstance(self.burn_in_ready, bool):
            raise TypeError("burn_in_ready must be a bool.")
        expected_ready = self.series_bar_count >= self.burn_in_min_bars
        if self.burn_in_ready != expected_ready:
            raise ValueError(
                f"burn_in_ready ({self.burn_in_ready}) contradicts series_bar_count="
                f"{self.series_bar_count} and burn_in_min_bars={self.burn_in_min_bars}."
            )
        expected_status: BurnInStatus = "READY" if self.burn_in_ready else "BURNING_IN"
        if self.burn_in_status != expected_status:
            raise ValueError(
                f"burn_in_status ({self.burn_in_status!r}) contradicts burn_in_ready="
                f"{self.burn_in_ready} (expected {expected_status!r})."
            )
        _require_non_negative_int(
            self.vwap_session_missing_slots_so_far, "vwap_session_missing_slots_so_far"
        )
        _require_non_negative_int(self.same_slot_sample_count, "same_slot_sample_count")
        if self.same_slot_diagnostic not in (
            None,
            "OK",
            "INSUFFICIENT_HISTORY",
            "ZERO_MEDIAN_BASELINE",
        ):
            raise ValueError(f"Invalid same_slot_diagnostic: {self.same_slot_diagnostic!r}.")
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
        object.__setattr__(
            self,
            "input_quality_flags",
            _copy_typed_tuple(self.input_quality_flags, str, "input_quality_flags"),
        )
        object.__setattr__(self, "warnings", _copy_typed_tuple(self.warnings, str, "warnings"))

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
            "config_hash_version": self.config_hash_version,
            "config_hash": self.config_hash,
            "series_id": self.series_id,
            "series_start_utc": self.series_start_utc,
            "series_bar_count": self.series_bar_count,
            "series_input_digest": self.series_input_digest,
            "series_digest_version": self.series_digest_version,
            "vwap_session_start_utc": self.vwap_session_start_utc,
            "vwap_session_bar_count": self.vwap_session_bar_count,
            "burn_in_policy_version": self.burn_in_policy_version,
            "burn_in_min_bars": self.burn_in_min_bars,
            "burn_in_ready": self.burn_in_ready,
            "burn_in_status": self.burn_in_status,
            "calendar_validation_status": self.calendar_validation_status,
            "vwap_session_opening_gap": self.vwap_session_opening_gap,
            "vwap_session_missing_slots_so_far": self.vwap_session_missing_slots_so_far,
            "vwap_session_completeness_so_far": self.vwap_session_completeness_so_far,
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
            "volatility_regime_intraday": self.volatility_regime_intraday,
            "overnight_gap_return": self.overnight_gap_return,
            "intraday_bar_log_return": self.intraday_bar_log_return,
            "atr_intraday": self.atr_intraday,
            "realized_volatility_intraday": self.realized_volatility_intraday,
            "volume_same_slot_median": self.volume_same_slot_median,
            "relative_volume_same_slot": self.relative_volume_same_slot,
            "preceding_intraday_gap": self.preceding_intraday_gap,
            "input_quality_flags": list(self.input_quality_flags),
            "warnings": list(self.warnings),
            "price_basis": self.price_basis,
            "same_slot_identity": self.same_slot_identity,
            "same_slot_sample_count": self.same_slot_sample_count,
            "same_slot_diagnostic": self.same_slot_diagnostic,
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
    config_hash_version: str
    config_hash: str
    burn_in_policy_version: str
    burn_in_min_bars: int
    series_digest_version: str
    calendar_validation_status: CalendarValidationStatus
    session_completeness: SessionCompletenessReport
    config: FeatureConfig
    warnings: tuple[str, ...] = ()
    price_basis: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.config, FeatureConfig):
            raise TypeError(f"config must be FeatureConfig (got {type(self.config).__name__}).")
        if self.feature_schema_version != FEATURE_SCHEMA_VERSION:
            raise ValueError(
                f"feature_schema_version must match controlled constant "
                f"{FEATURE_SCHEMA_VERSION!r} (got {self.feature_schema_version!r})."
            )
        if self.feature_engine_version != FEATURE_ENGINE_VERSION:
            raise ValueError(
                f"feature_engine_version must match controlled constant "
                f"{FEATURE_ENGINE_VERSION!r} (got {self.feature_engine_version!r})."
            )
        if self.config_hash_version != CONFIG_HASH_VERSION:
            raise ValueError(
                f"config_hash_version must match controlled constant "
                f"{CONFIG_HASH_VERSION!r} (got {self.config_hash_version!r})."
            )
        if self.burn_in_policy_version != BURN_IN_POLICY_VERSION:
            raise ValueError(
                f"burn_in_policy_version must match controlled constant "
                f"{BURN_IN_POLICY_VERSION!r} (got {self.burn_in_policy_version!r})."
            )
        if self.series_digest_version != SERIES_DIGEST_VERSION:
            raise ValueError(
                f"series_digest_version must match controlled constant "
                f"{SERIES_DIGEST_VERSION!r} (got {self.series_digest_version!r})."
            )
        _require_sha256_hex(self.config_hash, "config_hash")
        if self.config_hash != self.config.config_hash:
            raise ValueError(
                f"config_hash {self.config_hash!r} does not match config.config_hash "
                f"{self.config.config_hash!r}."
            )
        if self.burn_in_min_bars != self.config.effective_min_burn_in_bars:
            raise ValueError(
                f"burn_in_min_bars ({self.burn_in_min_bars}) does not match "
                f"config.effective_min_burn_in_bars ({self.config.effective_min_burn_in_bars})."
            )
        _require_non_negative_int(self.input_count, "input_count")
        _require_non_negative_int(self.output_count, "output_count")
        if self.output_count != self.input_count:
            raise ValueError(
                f"output_count ({self.output_count}) must equal input_count ({self.input_count})."
            )
        frozen_gaps = _copy_typed_tuple(self.intraday_gaps, IntradayGap, "intraday_gaps")
        object.__setattr__(self, "intraday_gaps", frozen_gaps)
        _require_non_negative_int(self.intraday_gap_count, "intraday_gap_count")
        if self.intraday_gap_count != len(frozen_gaps):
            raise ValueError(
                f"intraday_gap_count ({self.intraday_gap_count}) must equal "
                f"len(intraday_gaps) ({len(frozen_gaps)})."
            )
        if self.calendar_validation_status != self.session_completeness.calendar_validation_status:
            raise ValueError(
                f"calendar_validation_status ({self.calendar_validation_status!r}) contradicts "
                "session_completeness.calendar_validation_status "
                f"({self.session_completeness.calendar_validation_status!r})."
            )
        object.__setattr__(self, "warnings", _copy_typed_tuple(self.warnings, str, "warnings"))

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
            "config_hash_version": self.config_hash_version,
            "config_hash": self.config_hash,
            "burn_in_policy_version": self.burn_in_policy_version,
            "burn_in_min_bars": self.burn_in_min_bars,
            "series_digest_version": self.series_digest_version,
            "calendar_validation_status": self.calendar_validation_status,
            "session_completeness": self.session_completeness.to_dict(),
            "config": self.config.to_dict(),
            "warnings": list(self.warnings),
            "price_basis": self.price_basis,
        }


@dataclass(frozen=True)
class FeatureBatchResult:
    """Complete output of one causal feature-engine computation."""

    records: tuple[FeatureRecord, ...]
    summary: FeatureBatchSummary

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "records",
            _copy_typed_tuple(self.records, FeatureRecord, "records"),
        )
        if not isinstance(self.summary, FeatureBatchSummary):
            raise TypeError(
                f"summary must be FeatureBatchSummary (got {type(self.summary).__name__})."
            )
