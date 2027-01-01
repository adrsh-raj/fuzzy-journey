"""Pure-Python, strictly causal Phase 3 technical feature engine.

Accepts validated Phase 2 :class:`CanonicalCandle` records and produces immutable,
versioned :class:`FeatureRecord` snapshots with zero database dependency and zero
look-ahead access by construction.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fuzzy_journey.data.canonical.models import CanonicalCandle
from fuzzy_journey.data.validation.candles import DEFAULT_EXCHANGE_TIMEZONE
from fuzzy_journey.features.config import FeatureConfig
from fuzzy_journey.features.indicators.atr import WilderATRIndicator
from fuzzy_journey.features.indicators.ema import EMAIndicator
from fuzzy_journey.features.indicators.returns import ReturnsIndicator
from fuzzy_journey.features.indicators.rsi import WilderRSIIndicator
from fuzzy_journey.features.indicators.volatility import (
    RealizedVolatilityIndicator,
    VolatilityRegimeIndicator,
)
from fuzzy_journey.features.indicators.volume import RollingVolumeIndicator
from fuzzy_journey.features.indicators.vwap import SessionVWAPProxyIndicator
from fuzzy_journey.features.models import (
    CONTINUOUS_SESSION_CLASS,
    CORPORATE_ACTION_WARNING,
    INTRADAY_GAP_WARNING,
    REQUIRED_EXCHANGE,
    REQUIRED_INTERVAL,
    REQUIRED_SEGMENT,
    SESSION_VWAP_PROXY_WARNING,
    EmaAlignment,
    FeatureBatchResult,
    FeatureBatchSummary,
    FeatureInputError,
    FeatureRecord,
    IntradayGap,
)

_EXPECTED_BAR_DURATION = timedelta(minutes=5)
_EXCHANGE_TZ = ZoneInfo(DEFAULT_EXCHANGE_TIMEZONE)


def _parse_utc_timestamp(value: object, field_name: str, index: int) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise FeatureInputError(
            f"Record {index}: {field_name} must be a non-empty UTC ISO 8601 string."
        )
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise FeatureInputError(
            f"Record {index}: invalid ISO 8601 {field_name}={value!r}."
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise FeatureInputError(
            f"Record {index}: {field_name}={value!r} must have UTC timezone offset (+00:00)."
        )
    return parsed


def _is_finite_positive_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value) and value > 0.0


def _validate_candle(
    candle: object,
    index: int,
) -> tuple[CanonicalCandle, datetime, datetime]:
    if not isinstance(candle, CanonicalCandle):
        raise FeatureInputError(
            f"Record {index}: expected CanonicalCandle, got {type(candle).__name__}."
        )
    if candle.exchange != REQUIRED_EXCHANGE:
        raise FeatureInputError(
            f"Record {index}: exchange must be {REQUIRED_EXCHANGE!r} (got {candle.exchange!r})."
        )
    if candle.segment != REQUIRED_SEGMENT:
        raise FeatureInputError(
            f"Record {index}: segment must be {REQUIRED_SEGMENT!r} (got {candle.segment!r})."
        )
    if candle.interval != REQUIRED_INTERVAL:
        raise FeatureInputError(
            f"Record {index}: interval must be {REQUIRED_INTERVAL!r} (got {candle.interval!r})."
        )
    if not candle.instrument_key.strip():
        raise FeatureInputError(f"Record {index}: instrument_key must not be empty.")
    if not isinstance(candle.exchange_local_date, str) or not candle.exchange_local_date.strip():
        raise FeatureInputError(f"Record {index}: exchange_local_date must not be empty.")
    if not isinstance(candle.exchange_local_time, str) or not candle.exchange_local_time.strip():
        raise FeatureInputError(f"Record {index}: exchange_local_time must not be empty.")
    if candle.session_class != CONTINUOUS_SESSION_CLASS:
        raise FeatureInputError(
            f"Record {index}: only session_class={CONTINUOUS_SESSION_CLASS!r} is permitted "
            f"(got {candle.session_class!r}). Closing-auction and unclassified extended "
            "records must not be mixed into continuous features."
        )

    bar_start = _parse_utc_timestamp(candle.bar_start_utc, "bar_start_utc", index)
    bar_end = _parse_utc_timestamp(candle.bar_end_utc, "bar_end_utc", index)
    if bar_end <= bar_start:
        raise FeatureInputError(
            f"Record {index}: bar_end_utc ({candle.bar_end_utc}) must be after "
            f"bar_start_utc ({candle.bar_start_utc})."
        )
    if bar_end - bar_start != _EXPECTED_BAR_DURATION:
        raise FeatureInputError(
            f"Record {index}: 5m bar duration must equal 5 minutes "
            f"(got {bar_end - bar_start} for {candle.bar_start_utc}..{candle.bar_end_utc})."
        )

    ist_start = bar_start.astimezone(_EXCHANGE_TZ)
    expected_local_date = ist_start.date().isoformat()
    expected_local_time = ist_start.time().isoformat()
    if candle.exchange_local_date != expected_local_date:
        raise FeatureInputError(
            f"Record {index}: exchange_local_date {candle.exchange_local_date!r} does not match "
            f"bar_start_utc in {DEFAULT_EXCHANGE_TIMEZONE} ({expected_local_date!r})."
        )
    if candle.exchange_local_time != expected_local_time:
        raise FeatureInputError(
            f"Record {index}: exchange_local_time {candle.exchange_local_time!r} does not match "
            f"bar_start_utc in {DEFAULT_EXCHANGE_TIMEZONE} ({expected_local_time!r})."
        )

    for price_name, price_value in (
        ("open", candle.open),
        ("high", candle.high),
        ("low", candle.low),
        ("close", candle.close),
    ):
        if not _is_finite_positive_number(price_value):
            raise FeatureInputError(
                f"Record {index}: {price_name} must be finite and > 0 (got {price_value!r})."
            )
    if candle.high < max(candle.open, candle.close):
        raise FeatureInputError(
            f"Record {index}: high ({candle.high}) must be >= max(open, close) "
            f"({max(candle.open, candle.close)})."
        )
    if candle.low > min(candle.open, candle.close):
        raise FeatureInputError(
            f"Record {index}: low ({candle.low}) must be <= min(open, close) "
            f"({min(candle.open, candle.close)})."
        )
    if candle.high < candle.low:
        raise FeatureInputError(
            f"Record {index}: high ({candle.high}) must be >= low ({candle.low})."
        )
    if isinstance(candle.volume, bool) or not isinstance(candle.volume, int) or candle.volume < 0:
        raise FeatureInputError(
            f"Record {index}: volume must be a non-negative integer (got {candle.volume!r})."
        )
    if candle.open_interest is not None and (
        isinstance(candle.open_interest, bool)
        or not isinstance(candle.open_interest, int)
        or candle.open_interest < 0
    ):
        raise FeatureInputError(
            f"Record {index}: open_interest must be a non-negative integer or None "
            f"(got {candle.open_interest!r})."
        )

    return candle, bar_start, bar_end


def _compute_ema_alignment(
    ema_by_period: Mapping[int, float | None],
    alignment_periods: tuple[int, int, int],
) -> EmaAlignment | None:
    fast, mid, slow = (ema_by_period.get(p) for p in alignment_periods)
    if fast is None or mid is None or slow is None:
        return None
    if fast > mid > slow:
        return "UP"
    if fast < mid < slow:
        return "DOWN"
    return "MIXED"


def _compute_atr_normalized_spread(
    ema_by_period: Mapping[int, float | None],
    spread_periods: tuple[int, int],
    atr: float | None,
) -> float | None:
    fast, slow = (ema_by_period.get(p) for p in spread_periods)
    if fast is None or slow is None or atr is None or atr == 0.0:
        return None
    return (fast - slow) / atr


class FeatureEngine:
    """Strictly causal incremental feature engine for one NSE EQ 5m instrument stream.

    Because state advances one completed candle at a time via :meth:`step`, the output
    for bar ``t`` cannot observe any candle after ``t`` by construction.
    """

    def __init__(self, config: FeatureConfig | None = None) -> None:
        self._config = config if config is not None else FeatureConfig()
        self._emas = {p: EMAIndicator(p) for p in self._config.ema_periods}
        self._rsi = WilderRSIIndicator(self._config.rsi_period)
        self._atr = WilderATRIndicator(self._config.atr_period)
        self._vwap = SessionVWAPProxyIndicator()
        self._volume = RollingVolumeIndicator(
            sma_period=self._config.volume_sma_period,
            relative_period=self._config.relative_volume_period,
        )
        self._returns = ReturnsIndicator(self._config.return_horizons)
        self._realized_vol = RealizedVolatilityIndicator(self._config.realized_volatility_window)
        self._vol_regime = VolatilityRegimeIndicator(
            lookback=self._config.volatility_regime_lookback,
            low_percentile=self._config.volatility_regime_low_percentile,
            high_percentile=self._config.volatility_regime_high_percentile,
        )

        self._count = 0
        self._instrument_key: str | None = None
        self._provider: str | None = None
        self._normalization_version: str | None = None
        self._corporate_action_status: str | None = None
        self._prev_bar_start: datetime | None = None
        self._prev_bar_end: datetime | None = None
        self._prev_bar_end_str: str | None = None
        self._prev_local_date: str | None = None
        self._intraday_gaps: list[IntradayGap] = []

    @property
    def config(self) -> FeatureConfig:
        return self._config

    def step(self, candle: CanonicalCandle) -> FeatureRecord:
        """Validate and process the next completed continuous candle causally."""
        index = self._count
        validated, bar_start, bar_end = _validate_candle(candle, index)

        if self._instrument_key is None:
            self._instrument_key = validated.instrument_key
            self._provider = validated.provider
            self._normalization_version = validated.normalization_version
            self._corporate_action_status = validated.corporate_action_adjustment_status
        else:
            if validated.instrument_key != self._instrument_key:
                raise FeatureInputError(
                    f"Record {index}: mixed instrument_key {validated.instrument_key!r}; "
                    f"expected {self._instrument_key!r}."
                )
            if validated.provider != self._provider:
                raise FeatureInputError(
                    f"Record {index}: mixed provider {validated.provider!r}; "
                    f"expected {self._provider!r}."
                )
            if validated.normalization_version != self._normalization_version:
                raise FeatureInputError(
                    f"Record {index}: mixed normalization_version "
                    f"{validated.normalization_version!r}; "
                    f"expected {self._normalization_version!r}."
                )
            if validated.corporate_action_adjustment_status != self._corporate_action_status:
                raise FeatureInputError(
                    f"Record {index}: mixed corporate_action_adjustment_status "
                    f"{validated.corporate_action_adjustment_status!r}; "
                    f"expected {self._corporate_action_status!r}."
                )

        if self._prev_bar_start is not None:
            if bar_start == self._prev_bar_start:
                raise FeatureInputError(
                    f"Record {index}: duplicate bar_start_utc {validated.bar_start_utc!r}."
                )
            if bar_start < self._prev_bar_start:
                raise FeatureInputError(
                    f"Record {index}: out-of-order bar_start_utc {validated.bar_start_utc!r} "
                    f"(previous was {self._prev_bar_start.isoformat()})."
                )
        if self._prev_bar_end is not None and bar_start < self._prev_bar_end:
            raise FeatureInputError(
                f"Record {index}: overlapping bar_start_utc {validated.bar_start_utc!r} "
                f"before previous bar_end_utc {self._prev_bar_end_str!r}."
            )

        preceding_intraday_gap = False
        if (
            self._prev_local_date == validated.exchange_local_date
            and self._prev_bar_end is not None
            and self._prev_bar_end_str is not None
            and bar_start > self._prev_bar_end
        ):
            preceding_intraday_gap = True
            delta_seconds = int((bar_start - self._prev_bar_end).total_seconds())
            missing_minutes = delta_seconds // 60
            missing_bars: int | None = delta_seconds // 300 if delta_seconds % 300 == 0 else None
            self._intraday_gaps.append(
                IntradayGap(
                    exchange_local_date=validated.exchange_local_date,
                    previous_bar_end_utc=self._prev_bar_end_str,
                    next_bar_start_utc=validated.bar_start_utc,
                    missing_minutes=missing_minutes,
                    missing_bar_count=missing_bars,
                )
            )

        self._prev_bar_start = bar_start
        self._prev_bar_end = bar_end
        self._prev_bar_end_str = validated.bar_end_utc
        self._prev_local_date = validated.exchange_local_date
        self._count += 1

        ema_by_period = {
            p: indicator.update(validated.close) for p, indicator in self._emas.items()
        }
        rsi = self._rsi.update(validated.close)
        atr = self._atr.update(validated.high, validated.low, validated.close)
        session_vwap_proxy = self._vwap.update(
            validated.exchange_local_date,
            validated.high,
            validated.low,
            validated.close,
            validated.volume,
        )
        volume_sma, relative_volume = self._volume.update(validated.volume)
        pct_returns, log_returns = self._returns.update(validated.close)
        realized_volatility = self._realized_vol.update(validated.close)
        volatility_regime = self._vol_regime.update(realized_volatility)
        ema_alignment = _compute_ema_alignment(ema_by_period, self._config.ema_alignment_periods)
        atr_normalized_ema_spread = _compute_atr_normalized_spread(
            ema_by_period,
            self._config.ema_spread_periods,
            atr,
        )

        record_warnings: list[str] = []
        if validated.corporate_action_adjustment_status == "unconfirmed":
            record_warnings.append(CORPORATE_ACTION_WARNING)
        if preceding_intraday_gap:
            record_warnings.append(INTRADAY_GAP_WARNING)

        return FeatureRecord(
            exchange=validated.exchange,
            segment=validated.segment,
            instrument_key=validated.instrument_key,
            trading_symbol=validated.trading_symbol,
            interval=validated.interval,
            bar_start_utc=validated.bar_start_utc,
            bar_end_utc=validated.bar_end_utc,
            available_at_utc=validated.bar_end_utc,
            exchange_local_date=validated.exchange_local_date,
            exchange_local_time=validated.exchange_local_time,
            session_class=validated.session_class,
            session_classification_version=validated.session_classification_version,
            session_schedule_id=validated.session_schedule_id,
            historical_cas_eligibility_status=validated.historical_cas_eligibility_status,
            provider=validated.provider,
            source_raw_sha256=validated.source_raw_sha256,
            source_record_index=validated.source_record_index,
            normalization_version=validated.normalization_version,
            canonical_schema_version=validated.schema_version,
            corporate_action_adjustment_status=validated.corporate_action_adjustment_status,
            feature_schema_version=self._config.feature_schema_version,
            feature_engine_version=self._config.feature_engine_version,
            rsi=rsi,
            atr=atr,
            session_vwap_proxy=session_vwap_proxy,
            volume_sma=volume_sma,
            relative_volume=relative_volume,
            realized_volatility=realized_volatility,
            ema_alignment=ema_alignment,
            atr_normalized_ema_spread=atr_normalized_ema_spread,
            volatility_regime=volatility_regime,
            preceding_intraday_gap=preceding_intraday_gap,
            input_quality_flags=tuple(sorted(set(validated.quality_flags))),
            warnings=tuple(record_warnings),
            ema_by_period=ema_by_period,
            pct_returns=pct_returns,
            log_returns=log_returns,
        )

    def build_summary(self) -> FeatureBatchSummary:
        """Build an immutable audit summary for all candles processed so far."""
        batch_warnings: list[str] = [SESSION_VWAP_PROXY_WARNING]
        if self._corporate_action_status == "unconfirmed":
            batch_warnings.append(CORPORATE_ACTION_WARNING)
        if self._intraday_gaps:
            batch_warnings.append(INTRADAY_GAP_WARNING)
        return FeatureBatchSummary(
            instrument_key=self._instrument_key,
            input_count=self._count,
            output_count=self._count,
            intraday_gap_count=len(self._intraday_gaps),
            intraday_gaps=tuple(self._intraday_gaps),
            corporate_action_adjustment_status=self._corporate_action_status,
            normalization_version=self._normalization_version,
            feature_schema_version=self._config.feature_schema_version,
            feature_engine_version=self._config.feature_engine_version,
            config=self._config,
            warnings=tuple(batch_warnings),
        )


def compute_feature_batch(
    candles: Iterable[CanonicalCandle],
    *,
    config: FeatureConfig | None = None,
) -> FeatureBatchResult:
    """Compute immutable feature records and a gap/warning audit summary causally."""
    engine = FeatureEngine(config=config)
    records = tuple(engine.step(candle) for candle in candles)
    return FeatureBatchResult(records=records, summary=engine.build_summary())


def compute_features(
    candles: Iterable[CanonicalCandle],
    *,
    config: FeatureConfig | None = None,
) -> tuple[FeatureRecord, ...]:
    """Compute immutable feature records from canonical 5m continuous candles."""
    return compute_feature_batch(candles, config=config).records
