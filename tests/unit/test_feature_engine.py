"""Unit and property tests for Phase 3 FeatureEngine contracts and no-lookahead safety."""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from fuzzy_journey.data.canonical.models import CanonicalCandle
from fuzzy_journey.features import (
    CORPORATE_ACTION_WARNING,
    INTRADAY_GAP_WARNING,
    SESSION_VWAP_PROXY_WARNING,
    FeatureConfig,
    FeatureEngine,
    FeatureInputError,
    compute_feature_batch,
    compute_features,
)

IST = ZoneInfo("Asia/Kolkata")


def _make_candle(
    bar_start_ist: datetime,
    open_: float,
    high: float,
    low: float,
    close: float,
    volume: int = 100,
    *,
    instrument_key: str = "NSE_EQ|INE002A01018",
    trading_symbol: str | None = "RELIANCE",
    exchange: str = "NSE",
    segment: str = "NSE_EQ",
    interval: str = "5m",
    session_class: str = "continuous",
    corporate_action_adjustment_status: str = "unconfirmed",
    normalization_version: str = "1.0",
    provider: str = "upstox",
    source_record_index: int = 0,
    source_raw_sha256: str = "a" * 64,
    quality_flags: tuple[str, ...] = (),
) -> CanonicalCandle:
    bar_start_utc = bar_start_ist.astimezone(UTC)
    bar_end_utc = bar_start_utc + timedelta(minutes=5)
    return CanonicalCandle(
        exchange=exchange,
        segment=segment,
        instrument_key=instrument_key,
        trading_symbol=trading_symbol,
        interval=interval,
        bar_start_utc=bar_start_utc.isoformat(),
        bar_end_utc=bar_end_utc.isoformat(),
        exchange_local_date=bar_start_ist.date().isoformat(),
        exchange_local_time=bar_start_ist.strftime("%H:%M:%S"),
        original_source_timestamp=bar_start_ist.isoformat(),
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=volume,
        open_interest=0,
        session_class=session_class,
        session_classification_version="2.0",
        session_schedule_id="nse_eq_pre_cas_v2",
        cas_eligible_status="not_eligible",
        historical_cas_eligibility_status="NOT_APPLICABLE",
        provider=provider,
        source_raw_sha256=source_raw_sha256,
        source_record_index=source_record_index,
        ingested_at_utc="2027-01-01T00:00:00+00:00",
        corporate_action_adjustment_status=corporate_action_adjustment_status,
        normalization_version=normalization_version,
        quality_flags=quality_flags,
    )


def _generate_session_series(
    closes: list[float],
    *,
    start_ist: datetime | None = None,
    spread: float = 1.0,
    volume_base: int = 100,
) -> list[CanonicalCandle]:
    current = start_ist or datetime(2026, 7, 1, 9, 15, tzinfo=IST)
    candles: list[CanonicalCandle] = []
    for idx, close in enumerate(closes):
        # Roll to next trading day after 15:25 (75 continuous 5m bars/day)
        if current.hour > 15 or (current.hour == 15 and current.minute > 25):
            next_day = current.date() + timedelta(days=1)
            current = datetime(next_day.year, next_day.month, next_day.day, 9, 15, tzinfo=IST)
        candles.append(
            _make_candle(
                current,
                open_=close,
                high=close + spread,
                low=max(0.01, close - spread),
                close=close,
                volume=volume_base + idx,
                source_record_index=idx,
            )
        )
        current += timedelta(minutes=5)
    return candles


@pytest.mark.unit
def test_default_warmup_null_handling_and_availability_time() -> None:
    # 85 bars enough to warm up EMA50 (idx 49), RV20 (idx 20), and vol regime (idx 80).
    closes = [100.0 + 0.5 * i + (1.5 if i % 3 == 0 else -0.8) for i in range(85)]
    candles = _generate_session_series(closes)

    result = compute_feature_batch(candles)
    records = result.records
    assert len(records) == 85

    # Availability timestamp strictly equals bar_end_utc on every record.
    for candle, rec in zip(candles, records, strict=True):
        assert rec.available_at_utc == candle.bar_end_utc
        assert rec.available_at_utc != candle.bar_start_utc

    # Default warm-up boundaries:
    assert records[7].ema_by_period[9] is None
    assert records[8].ema_by_period[9] is not None
    assert records[18].ema_by_period[20] is None
    assert records[19].ema_by_period[20] is not None
    assert records[48].ema_by_period[50] is None
    assert records[49].ema_by_period[50] is not None
    assert records[48].ema_alignment is None
    assert records[49].ema_alignment in {"UP", "DOWN", "MIXED"}

    assert records[13].rsi is None
    assert records[14].rsi is not None
    assert records[12].atr is None
    assert records[13].atr is not None
    assert records[18].volume_sma is None
    assert records[19].volume_sma is not None
    assert records[19].relative_volume is None
    assert records[20].relative_volume is not None

    assert records[19].realized_volatility is None
    assert records[20].realized_volatility is not None
    assert records[79].volatility_regime is None
    assert records[80].volatility_regime in {"LOW", "NORMAL", "HIGH"}


@pytest.mark.unit
def test_ema_alignment_up_down_mixed_and_zero_atr_spread() -> None:
    cfg = FeatureConfig(
        ema_periods=(3, 5, 8),
        ema_alignment_periods=(3, 5, 8),
        ema_spread_periods=(3, 5),
        atr_period=3,
    )
    up_candles = _generate_session_series([100.0 + i for i in range(12)], spread=1.0)
    up_rec = compute_features(up_candles, config=cfg)[-1]
    assert up_rec.ema_alignment == "UP"
    assert up_rec.atr_normalized_ema_spread is not None
    assert up_rec.atr_normalized_ema_spread > 0.0

    down_candles = _generate_session_series([200.0 - i for i in range(12)], spread=1.0)
    down_rec = compute_features(down_candles, config=cfg)[-1]
    assert down_rec.ema_alignment == "DOWN"
    assert down_rec.atr_normalized_ema_spread is not None
    assert down_rec.atr_normalized_ema_spread < 0.0

    # Flat bars -> EMA3 == EMA5 == EMA8 -> MIXED, ATR == 0 -> spread is None
    flat_candles = _generate_session_series([100.0] * 12, spread=0.0)
    flat_rec = compute_features(flat_candles, config=cfg)[-1]
    assert flat_rec.ema_alignment == "MIXED"
    assert flat_rec.atr == 0.0
    assert flat_rec.atr_normalized_ema_spread is None


@pytest.mark.unit
def test_intraday_gap_flagged_and_overnight_transition_not_flagged() -> None:
    day1_a = _make_candle(datetime(2026, 7, 1, 9, 15, tzinfo=IST), 100, 101, 99, 100, 10)
    day1_b = _make_candle(
        datetime(2026, 7, 1, 9, 30, tzinfo=IST), 101, 102, 100, 101, 20
    )  # skips 09:20, 09:25
    day2_a = _make_candle(datetime(2026, 7, 2, 9, 15, tzinfo=IST), 105, 106, 104, 105, 30)

    result = compute_feature_batch((day1_a, day1_b, day2_a))
    assert result.summary.intraday_gap_count == 1
    assert result.records[0].preceding_intraday_gap is False
    assert result.records[1].preceding_intraday_gap is True
    assert INTRADAY_GAP_WARNING in result.records[1].warnings
    assert result.records[2].preceding_intraday_gap is False
    assert INTRADAY_GAP_WARNING not in result.records[2].warnings

    gap = result.summary.intraday_gaps[0]
    assert gap.exchange_local_date == "2026-07-01"
    assert gap.missing_minutes == 10
    assert gap.missing_bar_count == 2
    assert result.summary.output_count == 3  # no fabricated bars inserted
    # 1-bar return uses observed previous bar (09:15 -> 09:30), never fabricated
    assert result.records[1].pct_returns[1] == pytest.approx(0.01, abs=1e-12)


@pytest.mark.unit
def test_corporate_action_warning_and_quality_flags_propagated() -> None:
    c0 = _make_candle(
        datetime(2026, 7, 1, 9, 15, tzinfo=IST),
        100,
        125,
        95,
        100,
        0,
        quality_flags=("HIGH_INTRABAR_RANGE_OUTLIER", "ZERO_VOLUME"),
    )
    result = compute_feature_batch((c0,))
    rec = result.records[0]
    assert rec.corporate_action_adjustment_status == "unconfirmed"
    assert CORPORATE_ACTION_WARNING in rec.warnings
    assert CORPORATE_ACTION_WARNING in result.summary.warnings
    assert SESSION_VWAP_PROXY_WARNING in result.summary.warnings
    assert rec.input_quality_flags == ("HIGH_INTRABAR_RANGE_OUTLIER", "ZERO_VOLUME")
    assert rec.session_vwap_proxy is None


@pytest.mark.unit
def test_record_immutability_and_deterministic_replay() -> None:
    candles = _generate_session_series([100.0 + i for i in range(15)])
    first = compute_features(candles)
    second = compute_features(candles)
    assert first == second
    assert [r.to_dict() for r in first] == [r.to_dict() for r in second]

    with pytest.raises(TypeError):
        first[0].ema_by_period[9] = 999.0  # type: ignore[index]
    with pytest.raises(TypeError):
        first[0].pct_returns[1] = 0.5  # type: ignore[index]
    with pytest.raises(TypeError):
        first[0].log_returns[1] = 0.5  # type: ignore[index]


@pytest.mark.unit
def test_no_lookahead_future_modification_and_append() -> None:
    base_closes = [100.0 + math.sin(i / 3.0) * 4.0 + i * 0.2 for i in range(110)]
    base_candles = _generate_session_series(base_closes)
    base_records = compute_features(base_candles)

    cutoff = 85
    # 1. Prefix alone must match full-series prefix exactly.
    prefix_records = compute_features(base_candles[:cutoff])
    assert prefix_records == base_records[:cutoff]

    # 2. Dramatically alter future closes/highs/lows/volumes after cutoff.
    altered_future = [
        replace(
            c,
            open=c.open * 5.0,
            high=c.high * 6.0,
            low=c.low * 4.0,
            close=c.close * 5.5,
            volume=c.volume * 100,
        )
        for c in base_candles[cutoff:]
    ]
    altered_records = compute_features([*base_candles[:cutoff], *altered_future])
    assert altered_records[:cutoff] == base_records[:cutoff]

    # 3. Append extra future candles beyond original end.
    extra_start = datetime(2026, 7, 3, 9, 15, tzinfo=IST)
    extra_candles = _generate_session_series(
        [500.0 + i * 10.0 for i in range(15)],
        start_ist=extra_start,
        volume_base=99999,
    )
    extended_records = compute_features([*base_candles, *extra_candles])
    assert extended_records[: len(base_candles)] == base_records


@pytest.mark.unit
def test_rejects_duplicate_out_of_order_overlap_and_bad_sessions() -> None:
    t0 = datetime(2026, 7, 1, 9, 15, tzinfo=IST)
    t1 = datetime(2026, 7, 1, 9, 20, tzinfo=IST)
    c0 = _make_candle(t0, 100, 101, 99, 100)
    c1 = _make_candle(t1, 100, 102, 99, 101)

    with pytest.raises(FeatureInputError, match="duplicate"):
        compute_features((c0, c0))

    with pytest.raises(FeatureInputError, match="out-of-order"):
        compute_features((c1, c0))

    # F2 5-minute IST bar-grid alignment rejects non-grid starts (e.g., 09:17) immediately.
    off_grid = _make_candle(datetime(2026, 7, 1, 9, 17, tzinfo=IST), 100, 101, 99, 100)
    with pytest.raises(FeatureInputError, match="not aligned"):
        compute_features((c0, off_grid))

    auction = _make_candle(
        datetime(2026, 12, 7, 15, 30, tzinfo=IST),
        100,
        101,
        99,
        100,
        session_class="closing_auction",
    )
    with pytest.raises(FeatureInputError, match="closing_auction"):
        compute_features((auction,))

    unclassified = _make_candle(
        datetime(2026, 12, 7, 15, 30, tzinfo=IST),
        100,
        101,
        99,
        100,
        session_class="unclassified_extended",
    )
    with pytest.raises(FeatureInputError, match="unclassified_extended"):
        compute_features((unclassified,))

    other_instrument = _make_candle(t1, 100, 101, 99, 100, instrument_key="NSE_EQ|INE009A01021")
    with pytest.raises(FeatureInputError, match="mixed instrument_key"):
        compute_features((c0, other_instrument))

    non_eq = _make_candle(t0, 100, 101, 99, 100, segment="NSE_FO")
    with pytest.raises(FeatureInputError, match="segment"):
        compute_features((non_eq,))

    wrong_interval = _make_candle(t0, 100, 101, 99, 100, interval="1m")
    with pytest.raises(FeatureInputError, match="interval"):
        compute_features((wrong_interval,))

    with pytest.raises(FeatureInputError, match="expected CanonicalCandle"):
        compute_features(("not-a-candle",))  # type: ignore[arg-type]


@pytest.mark.unit
def test_empty_input_and_config_validation() -> None:
    empty = compute_feature_batch(())
    assert empty.records == ()
    assert empty.summary.input_count == 0
    assert empty.summary.output_count == 0
    assert empty.summary.instrument_key is None
    assert "config" in empty.summary.to_dict()

    with pytest.raises(ValueError, match="must all appear in ema_periods"):
        FeatureConfig(ema_periods=(3, 5, 8))
    with pytest.raises(ValueError, match="strictly ascending"):
        FeatureConfig(ema_periods=(20, 9, 50))
    with pytest.raises(ValueError, match=">= 2"):
        FeatureConfig(realized_volatility_window=1)
    with pytest.raises(ValueError, match="low < high"):
        FeatureConfig(volatility_regime_low_percentile=75, volatility_regime_high_percentile=25)


@pytest.mark.unit
def test_rejects_mismatched_exchange_local_date_and_time_and_preserves_state() -> None:
    t0 = datetime(2026, 7, 1, 9, 15, tzinfo=IST)
    t1 = datetime(2026, 7, 1, 9, 20, tzinfo=IST)
    t2 = datetime(2026, 7, 1, 9, 25, tzinfo=IST)
    c0 = _make_candle(t0, 100.0, 101.0, 99.0, 100.0, volume=100, source_record_index=0)
    c1 = _make_candle(t1, 100.0, 103.0, 99.5, 102.0, volume=200, source_record_index=1)
    c2 = _make_candle(t2, 102.0, 104.0, 101.0, 103.5, volume=150, source_record_index=2)

    bad_date = replace(c1, exchange_local_date="2026-07-02")
    bad_time_wrong = replace(c1, exchange_local_time="03:50:00")  # UTC time instead of IST
    bad_time_format = replace(c1, exchange_local_time="09:20")
    blank_time = replace(c1, exchange_local_time="   ")

    baseline_cfg = FeatureConfig(
        ema_periods=(2, 3, 4),
        ema_alignment_periods=(2, 3, 4),
        ema_spread_periods=(2, 3),
        rsi_period=2,
        atr_period=2,
        volume_sma_period=2,
        relative_volume_period=2,
        return_horizons=(1, 2),
        realized_volatility_window=2,
        volatility_regime_lookback=2,
    )
    baseline = FeatureEngine(config=baseline_cfg)
    base_records = (baseline.step(c0), baseline.step(c1), baseline.step(c2))
    base_summary = baseline.build_summary()

    engine = FeatureEngine(config=baseline_cfg)
    r0 = engine.step(c0)
    assert r0 == base_records[0]

    with pytest.raises(FeatureInputError, match="exchange_local_date"):
        engine.step(bad_date)
    with pytest.raises(FeatureInputError, match="exchange_local_time"):
        engine.step(bad_time_wrong)
    with pytest.raises(FeatureInputError, match="exchange_local_time"):
        engine.step(bad_time_format)
    with pytest.raises(FeatureInputError, match="exchange_local_time"):
        engine.step(blank_time)

    # Engine state and every indicator must be completely unaffected by rejected candles.
    r1 = engine.step(c1)
    r2 = engine.step(c2)
    assert (r0, r1, r2) == base_records
    assert engine.build_summary() == base_summary


@pytest.mark.unit
def test_feature_config_defensively_copies_mutable_sequences() -> None:
    ema_periods = [3, 5, 8]
    return_horizons = [1, 2, 4]
    alignment_periods = [3, 5, 8]
    spread_periods = [3, 5]

    cfg = FeatureConfig(
        ema_periods=ema_periods,  # type: ignore[arg-type]
        return_horizons=return_horizons,  # type: ignore[arg-type]
        ema_alignment_periods=alignment_periods,  # type: ignore[arg-type]
        ema_spread_periods=spread_periods,  # type: ignore[arg-type]
    )

    ema_periods[0] = 99
    ema_periods.append(120)
    return_horizons.clear()
    alignment_periods[2] = 99
    spread_periods[1] = 100

    assert isinstance(cfg.ema_periods, tuple)
    assert isinstance(cfg.return_horizons, tuple)
    assert isinstance(cfg.ema_alignment_periods, tuple)
    assert isinstance(cfg.ema_spread_periods, tuple)
    assert cfg.ema_periods == (3, 5, 8)
    assert cfg.return_horizons == (1, 2, 4)
    assert cfg.ema_alignment_periods == (3, 5, 8)
    assert cfg.ema_spread_periods == (3, 5)

    # dataclasses.replace also copies mutable inputs into immutable tuples.
    replaced_horizons = [1, 3, 6]
    cfg2 = replace(cfg, return_horizons=replaced_horizons)  # type: ignore[arg-type]
    replaced_horizons.append(12)
    assert isinstance(cfg2.return_horizons, tuple)
    assert cfg2.return_horizons == (1, 3, 6)

    with pytest.raises(TypeError, match="must be a tuple or sequence"):
        FeatureConfig(ema_periods="358")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="must be a tuple or sequence"):
        FeatureConfig(return_horizons={1, 3, 6})  # type: ignore[arg-type]


@pytest.mark.unit
def test_engine_exposes_overnight_intraday_and_same_slot_features_without_leakage() -> None:
    config = FeatureConfig(
        ema_periods=(2, 3, 4),
        ema_alignment_periods=(2, 3, 4),
        ema_spread_periods=(2, 3),
        rsi_period=2,
        atr_period=2,
        volume_sma_period=2,
        relative_volume_period=2,
        return_horizons=(1, 2),
        realized_volatility_window=2,
        volatility_regime_lookback=2,
        same_slot_volume_lookback=10,
        same_slot_volume_min_sessions=10,
    )
    engine = FeatureEngine(config=config)
    first_day = datetime(2026, 7, 1, 9, 15, tzinfo=IST)
    first = _make_candle(first_day, 100.0, 101.0, 99.0, 100.0, volume=100)
    second = _make_candle(first_day + timedelta(minutes=5), 100.0, 102.0, 99.0, 101.0, volume=100)
    next_day = datetime(2026, 7, 2, 9, 15, tzinfo=IST)
    opening = _make_candle(next_day, 106.0, 107.0, 105.0, 106.0, volume=100)
    next_bar = _make_candle(
        next_day + timedelta(minutes=5), 106.0, 108.0, 105.0, 107.06, volume=100
    )

    records = [
        engine.step(first),
        engine.step(second),
        engine.step(opening),
        engine.step(next_bar),
    ]
    assert records[0].overnight_gap_return is None
    assert records[1].overnight_gap_return is None
    assert records[2].overnight_gap_return == pytest.approx(0.04950495049504955)
    assert records[2].intraday_bar_log_return is None
    assert records[3].intraday_bar_log_return == pytest.approx(math.log(1.01))
    assert records[2].atr_intraday is not None
    assert records[2].atr is not None
    assert records[2].atr > records[2].atr_intraday
    # Both completed within-session returns are equal, so sample std dev is zero.
    assert records[3].realized_volatility_intraday == pytest.approx(0.0)
    assert records[3].volume_same_slot_median is None
    assert records[3].to_dict()["relative_volume_same_slot"] is None


@pytest.mark.unit
def test_intraday_volatility_regime_ignores_overnight_gap() -> None:
    config = FeatureConfig(
        ema_periods=(2, 3, 4),
        ema_alignment_periods=(2, 3, 4),
        ema_spread_periods=(2, 3),
        rsi_period=2,
        atr_period=2,
        volume_sma_period=2,
        relative_volume_period=2,
        return_horizons=(1, 2),
        realized_volatility_window=2,
        volatility_regime_lookback=2,
        same_slot_volume_lookback=10,
        same_slot_volume_min_sessions=10,
    )
    engine = FeatureEngine(config=config)
    first_day = datetime(2026, 7, 1, 9, 15, tzinfo=IST)
    first_day_closes = [100.0, 101.0, 102.01, 103.0301, 104.060401, 105.10100501]
    records = []
    for index, close in enumerate(first_day_closes):
        records.append(
            engine.step(
                _make_candle(
                    first_day + timedelta(minutes=5 * index),
                    close,
                    close * 1.001,
                    close * 0.999,
                    close,
                )
            )
        )

    second_day = datetime(2026, 7, 2, 9, 15, tzinfo=IST)
    for index, close in enumerate([200.0, 202.0, 204.02]):
        records.append(
            engine.step(
                _make_candle(
                    second_day + timedelta(minutes=5 * index),
                    close,
                    close * 1.001,
                    close * 0.999,
                    close,
                )
            )
        )

    assert records[6].volatility_regime == "HIGH"
    assert records[6].realized_volatility_intraday is None
    assert records[6].volatility_regime_intraday is None
    assert records[8].realized_volatility_intraday == pytest.approx(0.0, abs=1e-10)
    assert records[8].volatility_regime_intraday == "NORMAL"


@pytest.mark.unit
def test_burn_in_override_cannot_precede_indicator_warmup_floor() -> None:
    config = FeatureConfig(
        ema_periods=(3, 5, 8),
        ema_alignment_periods=(3, 5, 8),
        ema_spread_periods=(3, 5),
        rsi_period=3,
        atr_period=3,
        volume_sma_period=3,
        relative_volume_period=3,
        return_horizons=(1, 2),
        realized_volatility_window=2,
        volatility_regime_lookback=2,
        min_burn_in_bars=1,
    )
    assert config.effective_min_burn_in_bars >= 8
