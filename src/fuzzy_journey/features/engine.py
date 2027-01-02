"""Pure-Python, strictly causal, atomic Phase 3.1 technical feature engine.

Accepts validated Phase 2 :class:`CanonicalCandle` records and produces immutable,
versioned :class:`FeatureRecord` snapshots with:
- Series lineage digest and explicit minimum burn-in readiness (F1).
- 5-minute IST grid alignment and versioned session-schedule validation (F2).
- Expected-slot session completeness and causal partial-VWAP visibility (F3).
- Controlled code-level version provenance and deterministic config hash (F4).
- Compute-then-commit transactional :meth:`FeatureEngine.step` atomicity (F11).
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from fuzzy_journey.data.canonical.models import CanonicalCandle
from fuzzy_journey.data.corporate_actions.models import (
    AdjustmentPolicyError,
    PriceBasis,
    resolve_price_basis,
)
from fuzzy_journey.data.validation.candles import DEFAULT_EXCHANGE_TIMEZONE
from fuzzy_journey.data.validation.schedules import SessionSchedule
from fuzzy_journey.features.config import (
    BURN_IN_POLICY_VERSION,
    CONFIG_HASH_VERSION,
    FEATURE_ENGINE_VERSION,
    FEATURE_SCHEMA_VERSION,
    SERIES_DIGEST_VERSION,
    FeatureConfig,
)
from fuzzy_journey.features.indicators.atr import (
    IntradayWilderATRIndicator,
    WilderATRIndicator,
)
from fuzzy_journey.features.indicators.ema import EMAIndicator
from fuzzy_journey.features.indicators.returns import ReturnsIndicator
from fuzzy_journey.features.indicators.rsi import WilderRSIIndicator
from fuzzy_journey.features.indicators.volatility import (
    IntradayRealizedVolatilityIndicator,
    RealizedVolatilityIndicator,
    VolatilityRegimeIndicator,
)
from fuzzy_journey.features.indicators.volume import (
    RollingVolumeIndicator,
    SameSlotRelativeVolumeIndicator,
)
from fuzzy_journey.features.indicators.vwap import SessionVWAPProxyIndicator
from fuzzy_journey.features.models import (
    CALENDAR_NOT_ASSESSED_WARNING,
    COMPLETENESS_BOUNDARY_WARNING,
    CONTINUOUS_SESSION_CLASS,
    CORPORATE_ACTION_WARNING,
    INTRADAY_GAP_WARNING,
    MISSING_SESSION_WARNING,
    REQUIRED_EXCHANGE,
    REQUIRED_INTERVAL,
    REQUIRED_SEGMENT,
    SERIES_BURN_IN_INCOMPLETE_WARNING,
    SESSION_VWAP_PROXY_PARTIAL_WARNING,
    SESSION_VWAP_PROXY_WARNING,
    BurnInStatus,
    EmaAlignment,
    FeatureBatchResult,
    FeatureBatchSummary,
    FeatureInputError,
    FeatureRecord,
    IntradayGap,
)
from fuzzy_journey.features.session import (
    SessionContext,
    assess_vwap_completeness_so_far,
    build_completeness_report,
    validate_grid_and_session,
)

_EXPECTED_BAR_DURATION = timedelta(minutes=5)
_EXCHANGE_TZ = ZoneInfo(DEFAULT_EXCHANGE_TIMEZONE)
_SERIES_DIGEST_DOMAIN = b"fuzzy-journey:feature-series-v1\n"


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


def _canonical_float_token(value: float) -> str:
    """Return a platform-independent exact round-trip representation for a finite float."""
    normalized = 0.0 if value == 0.0 else float(value)
    return format(normalized, ".17g")


def _canonical_observation_bytes(
    candle: CanonicalCandle,
    bar_start: datetime,
    bar_end: datetime,
) -> bytes:
    """Serialize canonical feature-computation inputs deterministically.

    Contract (R7, H11): ``series_input_digest`` fingerprints **canonical feature-computation
    inputs only** — normalized UTC instants (``bar_start.isoformat()`` /
    ``bar_end.isoformat()`` so ``Z`` and ``+00:00`` produce identical digests),
    instrument/interval identity, session classification, schedule ID/version,
    corporate-action status, OHLCV, and ``open_interest``.

    Intentionally excluded:
    - Raw-file/delivery provenance (``source_raw_sha256``, ``source_record_index``,
      ``ingested_at_utc``) and mutable ``trading_symbol``, so identical canonical
      observations delivered by different raw artifacts yield identical series digests.
    - Non-arithmetic canonical metadata (``quality_flags`` and
      ``canonical_schema_version``), which remain preserved verbatim on each
      ``FeatureRecord`` rather than altering the numeric input-series digest.
    """
    payload = {
        "bar_end_utc": bar_end.isoformat(),
        "bar_start_utc": bar_start.isoformat(),
        "close": _canonical_float_token(candle.close),
        "corporate_action_adjustment_status": candle.corporate_action_adjustment_status,
        "exchange": candle.exchange,
        "exchange_local_date": candle.exchange_local_date,
        "exchange_local_time": candle.exchange_local_time,
        "high": _canonical_float_token(candle.high),
        "instrument_key": candle.instrument_key,
        "interval": candle.interval,
        "low": _canonical_float_token(candle.low),
        "open": _canonical_float_token(candle.open),
        "open_interest": candle.open_interest,
        "segment": candle.segment,
        "session_class": candle.session_class,
        "session_classification_version": candle.session_classification_version,
        "session_schedule_id": candle.session_schedule_id,
        "volume": candle.volume,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"
    return encoded.encode("utf-8")


def _validate_candle(
    candle: object,
    index: int,
    session_context: SessionContext | None,
) -> tuple[CanonicalCandle, datetime, datetime, datetime, SessionSchedule, PriceBasis]:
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
    for field_name in (
        "provider",
        "normalization_version",
        "corporate_action_adjustment_status",
        "schema_version",
    ):
        value = getattr(candle, field_name)
        if not isinstance(value, str) or not value.strip():
            raise FeatureInputError(f"Record {index}: {field_name} must be a non-empty string.")
    if (
        isinstance(candle.source_record_index, bool)
        or not isinstance(candle.source_record_index, int)
        or candle.source_record_index < 0
    ):
        raise FeatureInputError(
            f"Record {index}: source_record_index must be a non-negative integer."
        )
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
    # R8: Observed candles must never exceed an explicit AS-OF completion boundary.
    if (
        session_context is not None
        and session_context.session_complete_as_of_utc is not None
        and bar_end > session_context.session_complete_as_of_utc
    ):
        raise FeatureInputError(
            f"Record {index}: bar_end_utc ({bar_end.isoformat()}) exceeds "
            f"session_complete_as_of_utc ({session_context.session_complete_as_of_utc.isoformat()})"
            ". Future or incomplete bars cannot be processed as completed observations."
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

    schedule = validate_grid_and_session(candle, index, ist_start, session_context)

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

    try:
        resolved_basis = resolve_price_basis(candle.corporate_action_adjustment_status)
    except AdjustmentPolicyError as exc:
        raise FeatureInputError(f"Record {index}: {exc}") from exc
    if (
        session_context is not None
        and session_context.allowed_price_bases is not None
        and resolved_basis.value not in session_context.allowed_price_bases
    ):
        raise FeatureInputError(
            f"Record {index}: price_basis {resolved_basis.value!r} is not permitted by "
            f"SessionContext.allowed_price_bases={sorted(session_context.allowed_price_bases)!r}."
        )

    return candle, bar_start, bar_end, ist_start, schedule, resolved_basis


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
    spread = (fast - slow) / atr
    if not math.isfinite(spread):
        raise OverflowError("atr_normalized_ema_spread overflowed to non-finite.")
    return spread


class FeatureEngine:
    """Strictly causal, atomic incremental feature engine for one NSE EQ 5m stream.

    Because :meth:`step` computes every candidate update on cloned state and swaps
    state references only after :class:`FeatureRecord` construction succeeds, any
    validation or calculation failure leaves the engine completely unchanged.
    """

    def __init__(
        self,
        config: FeatureConfig | None = None,
        *,
        session_context: SessionContext | None = None,
    ) -> None:
        self._config = config if config is not None else FeatureConfig()
        self._session_context = session_context
        self._emas = {p: EMAIndicator(p) for p in self._config.ema_periods}
        self._rsi = WilderRSIIndicator(self._config.rsi_period)
        self._atr = WilderATRIndicator(self._config.atr_period)
        self._atr_intraday = IntradayWilderATRIndicator(self._config.atr_period)
        self._vwap = SessionVWAPProxyIndicator()
        self._volume = RollingVolumeIndicator(
            sma_period=self._config.volume_sma_period,
            relative_period=self._config.relative_volume_period,
        )
        self._same_slot_volume = SameSlotRelativeVolumeIndicator(
            lookback_sessions=self._config.same_slot_volume_lookback,
            min_sessions=self._config.same_slot_volume_min_sessions,
        )
        self._returns = ReturnsIndicator(self._config.return_horizons)
        self._realized_vol = RealizedVolatilityIndicator(self._config.realized_volatility_window)
        self._realized_vol_intraday = IntradayRealizedVolatilityIndicator(
            self._config.realized_volatility_window
        )
        self._vol_regime = VolatilityRegimeIndicator(
            lookback=self._config.volatility_regime_lookback,
            low_percentile=self._config.volatility_regime_low_percentile,
            high_percentile=self._config.volatility_regime_high_percentile,
        )
        self._vol_regime_intraday = VolatilityRegimeIndicator(
            lookback=self._config.volatility_regime_lookback,
            low_percentile=self._config.volatility_regime_low_percentile,
            high_percentile=self._config.volatility_regime_high_percentile,
        )

        self._hasher = hashlib.sha256(_SERIES_DIGEST_DOMAIN)
        self._count = 0
        self._instrument_key: str | None = None
        self._provider: str | None = None
        self._normalization_version: str | None = None
        self._corporate_action_status: str | None = None
        self._price_basis: str | None = None
        self._series_id: str | None = None
        self._series_start_utc: str | None = None
        self._vwap_session_start_utc: str | None = None
        self._vwap_session_bar_count = 0
        self._prev_bar_start: datetime | None = None
        self._prev_bar_end: datetime | None = None
        self._prev_bar_end_str: str | None = None
        self._prev_local_date: str | None = None
        self._last_close: float | None = None
        self._intraday_gaps: tuple[IntradayGap, ...] = ()
        self._observed_by_date: dict[date, frozenset[datetime]] = {}
        self._schedules_by_date: dict[date, SessionSchedule] = {}

    def _stage_tracking_state(
        self,
        *,
        bar_date: date,
        ist_start: datetime,
        prior_observed: frozenset[datetime],
        schedule: SessionSchedule,
        new_gap: IntradayGap | None,
    ) -> tuple[
        tuple[IntradayGap, ...], dict[date, frozenset[datetime]], dict[date, SessionSchedule]
    ]:
        """Prebuild next immutable/copied tracking containers before atomic commit (R5)."""
        next_gaps = (*self._intraday_gaps, new_gap) if new_gap is not None else self._intraday_gaps
        next_observed = {**self._observed_by_date, bar_date: prior_observed | {ist_start}}
        next_schedules = {**self._schedules_by_date, bar_date: schedule}
        return next_gaps, next_observed, next_schedules

    @property
    def config(self) -> FeatureConfig:
        return self._config

    @property
    def session_context(self) -> SessionContext | None:
        return self._session_context

    def step(self, candle: CanonicalCandle) -> FeatureRecord:
        """Validate and atomically advance the engine by one completed continuous candle."""
        index = self._count
        validated, bar_start, bar_end, ist_start, schedule, resolved_basis = _validate_candle(
            candle,
            index,
            self._session_context,
        )

        # Read-only stream consistency and ordering checks.
        if self._instrument_key is None:
            next_instrument_key = validated.instrument_key
            next_provider = validated.provider
            next_normalization_version = validated.normalization_version
            next_corporate_action_status = validated.corporate_action_adjustment_status
            next_price_basis = resolved_basis.value
            next_series_id = (
                f"{validated.instrument_key}:{validated.interval}:"
                f"{validated.normalization_version}:{validated.corporate_action_adjustment_status}"
            )
            next_series_start_utc = bar_start.isoformat()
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
            if resolved_basis.value != self._price_basis:
                raise FeatureInputError(
                    f"Record {index}: mixed price_basis {resolved_basis.value!r}; "
                    f"expected {self._price_basis!r}."
                )
            next_instrument_key = self._instrument_key
            next_provider = self._provider or validated.provider
            next_normalization_version = (
                self._normalization_version or validated.normalization_version
            )
            next_corporate_action_status = (
                self._corporate_action_status or validated.corporate_action_adjustment_status
            )
            next_price_basis = self._price_basis or resolved_basis.value
            next_series_id = self._series_id or ""
            next_series_start_utc = self._series_start_utc or bar_start.isoformat()

        if (
            self._prev_local_date is not None
            and self._session_context is not None
            and self._session_context.block_unhandled_corporate_actions
            and self._session_context.corporate_action_ex_dates
            and resolved_basis in {PriceBasis.RAW_UNADJUSTED, PriceBasis.UNCONFIRMED}
        ):
            prev_date_obj = date.fromisoformat(self._prev_local_date)
            cur_date_obj = ist_start.date()
            crossed = sorted(
                d.isoformat()
                for d in self._session_context.corporate_action_ex_dates
                if prev_date_obj < d <= cur_date_obj
            )
            if crossed:
                raise FeatureInputError(
                    f"Record {index}: unhandled corporate-action ex-date(s) {crossed} crossed "
                    f"between {self._prev_local_date} and {cur_date_obj.isoformat()} on "
                    f"price_basis={resolved_basis.value!r}."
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

        # Compute-then-commit: run every calculation on cloned state only.
        work_emas = {p: ind.clone() for p, ind in self._emas.items()}
        work_rsi = self._rsi.clone()
        work_atr = self._atr.clone()
        work_atr_intraday = self._atr_intraday.clone()
        work_vwap = self._vwap.clone()
        work_volume = self._volume.clone()
        work_same_slot_volume = self._same_slot_volume.clone()
        work_returns = self._returns.clone()
        work_realized_vol = self._realized_vol.clone()
        work_realized_vol_intraday = self._realized_vol_intraday.clone()
        work_vol_regime = self._vol_regime.clone()
        work_vol_regime_intraday = self._vol_regime_intraday.clone()
        work_hasher = self._hasher.copy()

        preceding_intraday_gap = False
        new_gap: IntradayGap | None = None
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
            new_gap = IntradayGap(
                exchange_local_date=validated.exchange_local_date,
                previous_bar_end_utc=self._prev_bar_end_str,
                next_bar_start_utc=validated.bar_start_utc,
                missing_minutes=missing_minutes,
                missing_bar_count=missing_bars,
            )

        bar_date = ist_start.date()
        prior_observed = self._observed_by_date.get(bar_date, frozenset())
        opening_gap, missing_so_far, vwap_completeness_so_far = assess_vwap_completeness_so_far(
            bar_date,
            ist_start,
            prior_observed,
            schedule,
            _EXCHANGE_TZ,
        )

        if self._prev_local_date != validated.exchange_local_date:
            next_vwap_start = validated.bar_start_utc
            next_vwap_count = 1
        else:
            next_vwap_start = self._vwap_session_start_utc or validated.bar_start_utc
            next_vwap_count = self._vwap_session_bar_count + 1

        ema_by_period = {p: ind.update(validated.close) for p, ind in work_emas.items()}
        rsi = work_rsi.update(validated.close)
        atr = work_atr.update(validated.high, validated.low, validated.close)
        session_vwap_proxy = work_vwap.update(
            validated.exchange_local_date,
            validated.high,
            validated.low,
            validated.close,
            validated.volume,
        )
        volume_sma, relative_volume = work_volume.update(validated.volume)
        slot_regime = (
            "special_override" if schedule.cas_applicability == "special_override" else "regular"
        )
        same_slot_key = (
            f"{validated.session_class}:{slot_regime}:{validated.exchange_local_time[:5]}"
        )
        (
            volume_same_slot_median,
            relative_volume_same_slot,
            same_slot_sample_count,
            same_slot_identity,
            same_slot_diagnostic,
        ) = work_same_slot_volume.update_with_diagnostics(
            validated.exchange_local_date,
            validated.exchange_local_time,
            validated.volume,
            slot_identity=same_slot_key,
        )
        pct_returns, log_returns = work_returns.update(validated.close)
        realized_volatility = work_realized_vol.update(validated.close)
        volatility_regime = work_vol_regime.update(realized_volatility)
        intraday_bar_log_return, realized_volatility_intraday = work_realized_vol_intraday.update(
            validated.exchange_local_date, validated.close
        )
        volatility_regime_intraday = work_vol_regime_intraday.update(realized_volatility_intraday)
        atr_intraday = work_atr_intraday.update(
            validated.exchange_local_date,
            validated.high,
            validated.low,
            validated.close,
        )
        overnight_gap_return: float | None = None
        if (
            self._prev_local_date is not None
            and (self._prev_local_date != validated.exchange_local_date)
            and self._last_close is not None
            and not opening_gap
        ):
            overnight_gap_return = validated.open / self._last_close - 1.0
            if not math.isfinite(overnight_gap_return):
                raise OverflowError("overnight_gap_return overflowed to non-finite.")
        next_last_close = validated.close
        ema_alignment = _compute_ema_alignment(ema_by_period, self._config.ema_alignment_periods)
        atr_normalized_ema_spread = _compute_atr_normalized_spread(
            ema_by_period,
            self._config.ema_spread_periods,
            atr,
        )

        work_hasher.update(_canonical_observation_bytes(validated, bar_start, bar_end))
        series_input_digest = work_hasher.hexdigest()
        next_count = self._count + 1
        burn_in_min = self._config.effective_min_burn_in_bars
        burn_in_ready = next_count >= burn_in_min
        burn_in_status: BurnInStatus = "READY" if burn_in_ready else "BURNING_IN"
        cal_status = (
            self._session_context.calendar_validation_status
            if self._session_context is not None
            else "NOT_ASSESSED"
        )

        record_warnings: list[str] = []
        if resolved_basis == PriceBasis.UNCONFIRMED:
            record_warnings.append(CORPORATE_ACTION_WARNING)
        if preceding_intraday_gap:
            record_warnings.append(INTRADAY_GAP_WARNING)
        if not burn_in_ready:
            record_warnings.append(SERIES_BURN_IN_INCOMPLETE_WARNING)
        if vwap_completeness_so_far == "PARTIAL_SO_FAR":
            record_warnings.append(SESSION_VWAP_PROXY_PARTIAL_WARNING)
        if cal_status == "NOT_ASSESSED":
            record_warnings.append(CALENDAR_NOT_ASSESSED_WARNING)

        record = FeatureRecord(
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
            feature_schema_version=FEATURE_SCHEMA_VERSION,
            feature_engine_version=FEATURE_ENGINE_VERSION,
            config_hash_version=CONFIG_HASH_VERSION,
            config_hash=self._config.config_hash,
            series_id=next_series_id,
            series_start_utc=next_series_start_utc,
            series_bar_count=next_count,
            series_input_digest=series_input_digest,
            series_digest_version=SERIES_DIGEST_VERSION,
            vwap_session_start_utc=next_vwap_start,
            vwap_session_bar_count=next_vwap_count,
            burn_in_policy_version=BURN_IN_POLICY_VERSION,
            burn_in_min_bars=burn_in_min,
            burn_in_ready=burn_in_ready,
            burn_in_status=burn_in_status,
            calendar_validation_status=cal_status,
            vwap_session_opening_gap=opening_gap,
            vwap_session_missing_slots_so_far=missing_so_far,
            vwap_session_completeness_so_far=vwap_completeness_so_far,
            rsi=rsi,
            atr=atr,
            session_vwap_proxy=session_vwap_proxy,
            volume_sma=volume_sma,
            relative_volume=relative_volume,
            realized_volatility=realized_volatility,
            ema_alignment=ema_alignment,
            atr_normalized_ema_spread=atr_normalized_ema_spread,
            volatility_regime=volatility_regime,
            volatility_regime_intraday=volatility_regime_intraday,
            overnight_gap_return=overnight_gap_return,
            intraday_bar_log_return=intraday_bar_log_return,
            atr_intraday=atr_intraday,
            realized_volatility_intraday=realized_volatility_intraday,
            volume_same_slot_median=volume_same_slot_median,
            relative_volume_same_slot=relative_volume_same_slot,
            preceding_intraday_gap=preceding_intraday_gap,
            input_quality_flags=tuple(sorted(set(validated.quality_flags))),
            warnings=tuple(record_warnings),
            ema_by_period=ema_by_period,
            pct_returns=pct_returns,
            log_returns=log_returns,
            price_basis=next_price_basis,
            same_slot_identity=same_slot_identity,
            same_slot_sample_count=same_slot_sample_count,
            same_slot_diagnostic=same_slot_diagnostic,
        )

        # Stage next tracking containers completely before commit (R5).
        next_intraday_gaps, next_observed_by_date, next_schedules_by_date = (
            self._stage_tracking_state(
                bar_date=bar_date,
                ist_start=ist_start,
                prior_observed=prior_observed,
                schedule=schedule,
                new_gap=new_gap,
            )
        )

        # Atomic commit block: pure reference assignments only (zero allocation/mutation).
        self._emas = work_emas
        self._rsi = work_rsi
        self._atr = work_atr
        self._atr_intraday = work_atr_intraday
        self._vwap = work_vwap
        self._volume = work_volume
        self._same_slot_volume = work_same_slot_volume
        self._returns = work_returns
        self._realized_vol = work_realized_vol
        self._realized_vol_intraday = work_realized_vol_intraday
        self._vol_regime = work_vol_regime
        self._vol_regime_intraday = work_vol_regime_intraday
        self._hasher = work_hasher
        self._instrument_key = next_instrument_key
        self._provider = next_provider
        self._normalization_version = next_normalization_version
        self._corporate_action_status = next_corporate_action_status
        self._price_basis = next_price_basis
        self._series_id = next_series_id
        self._series_start_utc = next_series_start_utc
        self._vwap_session_start_utc = next_vwap_start
        self._vwap_session_bar_count = next_vwap_count
        self._prev_bar_start = bar_start
        self._prev_bar_end = bar_end
        self._prev_bar_end_str = validated.bar_end_utc
        self._prev_local_date = validated.exchange_local_date
        self._last_close = next_last_close
        self._count = next_count
        self._intraday_gaps = next_intraday_gaps
        self._observed_by_date = next_observed_by_date
        self._schedules_by_date = next_schedules_by_date

        return record

    def build_summary(self) -> FeatureBatchSummary:
        """Build an immutable audit summary for all candles committed so far."""
        completeness = build_completeness_report(
            self._observed_by_date,
            self._schedules_by_date,
            self._session_context,
            _EXCHANGE_TZ,
        )
        batch_warnings: list[str] = [SESSION_VWAP_PROXY_WARNING]
        if self._price_basis == PriceBasis.UNCONFIRMED.value:
            batch_warnings.append(CORPORATE_ACTION_WARNING)
        if self._intraday_gaps:
            batch_warnings.append(INTRADAY_GAP_WARNING)
        if self._count > 0 and self._count < self._config.effective_min_burn_in_bars:
            batch_warnings.append(SERIES_BURN_IN_INCOMPLETE_WARNING)
        if completeness.calendar_validation_status == "NOT_ASSESSED":
            batch_warnings.append(CALENDAR_NOT_ASSESSED_WARNING)
        if completeness.completeness_boundary_mode == "UNSPECIFIED":
            batch_warnings.append(COMPLETENESS_BOUNDARY_WARNING)
        if completeness.missing_trading_dates:
            batch_warnings.append(MISSING_SESSION_WARNING)
        has_partial_observed = any(
            s.observed_slot_count > 0
            and (s.missing_opening_slots or s.missing_interior_slots or s.missing_closing_slots)
            for s in completeness.sessions
        )
        if has_partial_observed:
            batch_warnings.append(SESSION_VWAP_PROXY_PARTIAL_WARNING)

        return FeatureBatchSummary(
            instrument_key=self._instrument_key,
            input_count=self._count,
            output_count=self._count,
            intraday_gap_count=len(self._intraday_gaps),
            intraday_gaps=self._intraday_gaps,
            corporate_action_adjustment_status=self._corporate_action_status,
            normalization_version=self._normalization_version,
            feature_schema_version=FEATURE_SCHEMA_VERSION,
            feature_engine_version=FEATURE_ENGINE_VERSION,
            config_hash_version=CONFIG_HASH_VERSION,
            config_hash=self._config.config_hash,
            burn_in_policy_version=BURN_IN_POLICY_VERSION,
            burn_in_min_bars=self._config.effective_min_burn_in_bars,
            series_digest_version=SERIES_DIGEST_VERSION,
            calendar_validation_status=completeness.calendar_validation_status,
            session_completeness=completeness,
            config=self._config,
            warnings=tuple(batch_warnings),
            price_basis=self._price_basis,
        )


def compute_feature_batch(
    candles: Iterable[CanonicalCandle],
    *,
    config: FeatureConfig | None = None,
    session_context: SessionContext | None = None,
) -> FeatureBatchResult:
    """Compute immutable feature records and a lineage/completeness summary causally."""
    engine = FeatureEngine(config=config, session_context=session_context)
    records = tuple(engine.step(candle) for candle in candles)
    return FeatureBatchResult(records=records, summary=engine.build_summary())


def compute_features(
    candles: Iterable[CanonicalCandle],
    *,
    config: FeatureConfig | None = None,
    session_context: SessionContext | None = None,
) -> tuple[FeatureRecord, ...]:
    """Compute immutable feature records from canonical 5m continuous candles."""
    return compute_feature_batch(candles, config=config, session_context=session_context).records
