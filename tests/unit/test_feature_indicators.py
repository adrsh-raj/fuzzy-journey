"""Independent hand-calculated unit tests for Phase 3 pure-Python indicators."""

from __future__ import annotations

import math

import pytest

from fuzzy_journey.features.indicators import (
    EMAIndicator,
    IntradayRealizedVolatilityIndicator,
    IntradayWilderATRIndicator,
    RealizedVolatilityIndicator,
    ReturnsIndicator,
    RollingVolumeIndicator,
    SameSlotRelativeVolumeIndicator,
    SessionVWAPProxyIndicator,
    VolatilityRegimeIndicator,
    WilderATRIndicator,
    WilderRSIIndicator,
    nearest_rank_percentile,
)


@pytest.mark.unit
def test_ema_hand_calculated_and_alpha() -> None:
    indicator = EMAIndicator(period=3)
    assert math.isclose(indicator.alpha, 0.5, rel_tol=0.0, abs_tol=1e-12)

    closes = [10.0, 12.0, 14.0, 16.0, 13.0]
    outputs = [indicator.update(c) for c in closes]

    assert outputs[:2] == [None, None]
    assert outputs[2] == pytest.approx(12.0, abs=1e-12)
    assert outputs[3] == pytest.approx(14.0, abs=1e-12)
    assert outputs[4] == pytest.approx(13.5, abs=1e-12)


@pytest.mark.unit
def test_ema_default_9_warmup() -> None:
    indicator = EMAIndicator(period=9)
    outputs = [indicator.update(float(i)) for i in range(1, 11)]
    assert all(v is None for v in outputs[:8])
    assert outputs[8] == pytest.approx(5.0, abs=1e-12)  # mean(1..9)
    # alpha = 2 / 10 = 0.2 -> 0.2 * 10 + 0.8 * 5 = 6.0
    assert outputs[9] == pytest.approx(6.0, abs=1e-12)


@pytest.mark.unit
def test_rsi_wilder_hand_calculated() -> None:
    indicator = WilderRSIIndicator(period=3)
    closes = [10.0, 12.0, 11.0, 14.0, 13.0]
    outputs = [indicator.update(c) for c in closes]

    assert outputs[:3] == [None, None, None]
    # First RSI at 4th close (3rd change): avg_gain=5/3, avg_loss=1/3, RS=5 -> 250/3
    assert outputs[3] == pytest.approx(250.0 / 3.0, abs=1e-12)
    # Second RSI at 5th close: avg_gain=10/9, avg_loss=5/9, RS=2 -> 200/3
    assert outputs[4] == pytest.approx(200.0 / 3.0, abs=1e-12)


@pytest.mark.unit
def test_rsi_default_14_warmup_and_edge_cases() -> None:
    # Flat closes: avg_gain == 0 and avg_loss == 0 -> 50.0
    flat = WilderRSIIndicator(period=14)
    flat_out = [flat.update(100.0) for _ in range(16)]
    assert all(v is None for v in flat_out[:14])
    assert flat_out[14] == pytest.approx(50.0, abs=1e-12)
    assert flat_out[15] == pytest.approx(50.0, abs=1e-12)

    # Strictly rising closes: avg_loss == 0 and avg_gain > 0 -> 100.0
    up = WilderRSIIndicator(period=14)
    up_out = [up.update(100.0 + i) for i in range(16)]
    assert all(v is None for v in up_out[:14])
    assert up_out[14] == pytest.approx(100.0, abs=1e-12)
    assert up_out[15] == pytest.approx(100.0, abs=1e-12)

    # Strictly falling closes: avg_gain == 0 and avg_loss > 0 -> 0.0
    down = WilderRSIIndicator(period=14)
    down_out = [down.update(200.0 - i) for i in range(16)]
    assert all(v is None for v in down_out[:14])
    assert down_out[14] == pytest.approx(0.0, abs=1e-12)
    assert down_out[15] == pytest.approx(0.0, abs=1e-12)


@pytest.mark.unit
def test_atr_wilder_hand_calculated_including_overnight_gap() -> None:
    indicator = WilderATRIndicator(period=3)
    # Bar 0: TR = 12 - 8 = 4
    assert indicator.update(12.0, 8.0, 10.0) is None
    # Bar 1: prev_close=10, TR = max(6, |15-10|, |9-10|) = 6
    assert indicator.update(15.0, 9.0, 14.0) is None
    # Bar 2 (next session gap up): prev_close=14, TR = max(4, |22-14|, |18-14|) = 8
    # ATR = (4 + 6 + 8) / 3 = 6.0
    assert indicator.update(22.0, 18.0, 20.0) == pytest.approx(6.0, abs=1e-12)
    # Bar 3 (gap down): prev_close=20, TR = max(4, |16-20|, |12-20|) = 8
    # ATR = (6*2 + 8) / 3 = 20/3
    assert indicator.update(16.0, 12.0, 13.0) == pytest.approx(20.0 / 3.0, abs=1e-12)


@pytest.mark.unit
def test_session_vwap_proxy_zero_volume_and_session_reset() -> None:
    vwap = SessionVWAPProxyIndicator()
    # Day 1 bar 0: TP=(12+9+9)/3=10, V=100 -> 10.0
    assert vwap.update("2026-12-01", 12.0, 9.0, 9.0, 100) == pytest.approx(10.0, abs=1e-12)
    # Day 1 bar 1: V=0 -> contributes zero, retains 10.0
    assert vwap.update("2026-12-01", 20.0, 10.0, 12.0, 0) == pytest.approx(10.0, abs=1e-12)
    # Day 1 bar 2: TP=(22+19+19)/3=20, V=100 -> (1000+2000)/200 = 15.0
    assert vwap.update("2026-12-01", 22.0, 19.0, 19.0, 100) == pytest.approx(15.0, abs=1e-12)
    # Day 2 bar 0: resets; V=0 -> cumulative volume is 0 -> None
    assert vwap.update("2026-12-02", 50.0, 40.0, 45.0, 0) is None
    # Day 2 bar 1: TP=30, V=50 -> 30.0
    assert vwap.update("2026-12-02", 32.0, 28.0, 30.0, 50) == pytest.approx(30.0, abs=1e-12)


@pytest.mark.unit
def test_rolling_volume_warmup_relative_exclusion_and_zero_baseline() -> None:
    vol = RollingVolumeIndicator(sma_period=3, relative_period=3)
    assert vol.update(10) == (None, None)
    assert vol.update(20) == (None, None)
    sma2, rvol2 = vol.update(30)
    assert sma2 == pytest.approx(20.0, abs=1e-12)
    # Relative volume requires 3 PRECEDING bars (excluding current bar 30).
    assert rvol2 is None
    sma3, rvol3 = vol.update(60)
    assert sma3 == pytest.approx(110.0 / 3.0, abs=1e-12)
    # Preceding 3 bars are [10, 20, 30] -> mean 20 -> 60 / 20 = 3.0
    assert rvol3 == pytest.approx(3.0, abs=1e-12)

    zero_vol = RollingVolumeIndicator(sma_period=3, relative_period=3)
    assert zero_vol.update(0) == (None, None)
    assert zero_vol.update(0) == (None, None)
    assert zero_vol.update(0) == (0.0, None)
    sma_z, rvol_z = zero_vol.update(50)
    assert sma_z == pytest.approx(50.0 / 3.0, abs=1e-12)
    assert rvol_z is None  # baseline average is 0


@pytest.mark.unit
def test_returns_horizons_1_3_6() -> None:
    ind = ReturnsIndicator(horizons=(1, 3, 6))
    closes = [100.0, 110.0, 121.0, 100.0, 105.0, 110.0, 200.0]
    results = [ind.update(c) for c in closes]

    assert results[0] == ({1: None, 3: None, 6: None}, {1: None, 3: None, 6: None})
    pct1, log1 = results[1]
    assert pct1[1] == pytest.approx(0.1, abs=1e-12)
    assert log1[1] == pytest.approx(math.log(1.1), abs=1e-12)
    assert pct1[3] is None and pct1[6] is None

    pct3, log3 = results[3]
    assert pct3[3] == pytest.approx(0.0, abs=1e-12)
    assert log3[3] == pytest.approx(0.0, abs=1e-12)
    assert pct3[6] is None

    pct6, log6 = results[6]
    assert pct6[6] == pytest.approx(1.0, abs=1e-12)
    assert log6[6] == pytest.approx(math.log(2.0), abs=1e-12)


@pytest.mark.unit
def test_realized_volatility_ddof1_hand_calculated() -> None:
    ind = RealizedVolatilityIndicator(window=3)
    # 1-bar log returns are exactly [1.0, 3.0, 1.0]
    closes = [100.0, 100.0 * math.exp(1.0), 100.0 * math.exp(4.0), 100.0 * math.exp(5.0)]
    outputs = [ind.update(c) for c in closes]
    assert outputs[:3] == [None, None, None]
    # mean = 5/3, sample variance (ddof=1) = (4/9 + 16/9 + 4/9) / 2 = 4/3
    assert outputs[3] == pytest.approx(math.sqrt(4.0 / 3.0), abs=1e-12)


@pytest.mark.unit
def test_nearest_rank_percentile_and_volatility_regime_boundaries() -> None:
    # Exact integer ceiling check (14 * 100 / 100 == 14, avoids float 14.000000000000002)
    seq = [float(i) for i in range(1, 101)]
    assert nearest_rank_percentile(seq, 14) == 14.0
    assert nearest_rank_percentile(seq, 25) == 25.0
    assert nearest_rank_percentile(seq, 75) == 75.0

    # Regime uses strictly preceding observations (excluding current value).
    regime = VolatilityRegimeIndicator(lookback=4, low_percentile=25, high_percentile=75)
    assert regime.update(None) is None
    assert regime.update(0.10) is None
    assert regime.update(0.20) is None
    assert regime.update(0.30) is None
    assert regime.update(0.40) is None  # 4th valid value populates history; still None
    # Preceding 4 are [0.10, 0.20, 0.30, 0.40] -> p25=0.10, p75=0.30
    assert regime.update(0.09) == "LOW"
    # Next window: [0.20, 0.30, 0.40, 0.09] sorted [0.09, 0.20, 0.30, 0.40] -> p25=0.09, p75=0.30
    assert regime.update(0.30) == "NORMAL"  # equal to p75 is NORMAL
    # Next window: [0.30, 0.40, 0.09, 0.30] sorted [0.09, 0.30, 0.30, 0.40] -> p25=0.09, p75=0.30
    assert regime.update(0.31) == "HIGH"
    # Next window: [0.40, 0.09, 0.30, 0.31] sorted [0.09, 0.30, 0.31, 0.40] -> p25=0.09, p75=0.31
    assert regime.update(0.09) == "NORMAL"  # equal to p25 is NORMAL


@pytest.mark.unit
@pytest.mark.parametrize(
    "factory",
    [
        lambda: EMAIndicator(0),
        lambda: EMAIndicator(True),
        lambda: WilderRSIIndicator(-1),
        lambda: WilderATRIndicator(0),
        lambda: RollingVolumeIndicator(0, 5),
        lambda: RollingVolumeIndicator(5, 0),
        lambda: ReturnsIndicator(()),
        lambda: ReturnsIndicator((1, 1)),
        lambda: RealizedVolatilityIndicator(1),
        lambda: VolatilityRegimeIndicator(0, 25, 75),
        lambda: VolatilityRegimeIndicator(5, 75, 25),
    ],
)
def test_indicator_parameter_validation(factory: object) -> None:
    assert callable(factory)
    with pytest.raises(ValueError):
        factory()



@pytest.mark.unit
def test_intraday_atr_excludes_overnight_gap_from_true_range() -> None:
    total = WilderATRIndicator(period=2)
    intraday = IntradayWilderATRIndicator(period=2)

    # Day 1: both true ranges are two points, so both ATRs seed at 2.
    assert total.update(101.0, 99.0, 100.0) is None
    assert intraday.update("2026-07-01", 101.0, 99.0, 100.0) is None
    assert total.update(102.0, 100.0, 101.0) == pytest.approx(2.0)
    assert intraday.update("2026-07-01", 102.0, 100.0, 101.0) == pytest.approx(2.0)

    # Day 2 opens ~5% above prior close. Total ATR includes the overnight gap;
    # intraday ATR uses only the new session's high-low range.
    total_value = total.update(107.0, 105.0, 106.0)
    intraday_value = intraday.update("2026-07-02", 107.0, 105.0, 106.0)
    assert total_value == pytest.approx(4.0)
    assert intraday_value == pytest.approx(2.0)


@pytest.mark.unit
def test_intraday_realized_volatility_resets_return_at_session_open() -> None:
    indicator = IntradayRealizedVolatilityIndicator(window=2)
    assert indicator.update("2026-07-01", 100.0) == (None, None)
    first_return, first_vol = indicator.update("2026-07-01", 101.0)
    assert first_return == pytest.approx(math.log(1.01))
    assert first_vol is None

    # A 10% overnight gap must not become an intraday log return.
    assert indicator.update("2026-07-02", 111.1) == (None, None)
    second_return, intraday_vol = indicator.update("2026-07-02", 112.211)
    assert second_return == pytest.approx(math.log(1.01))
    assert intraday_vol == pytest.approx(0.0, abs=1e-12)


@pytest.mark.unit
def test_same_slot_relative_volume_uses_only_prior_sessions() -> None:
    indicator = SameSlotRelativeVolumeIndicator(lookback_sessions=20, min_sessions=10)
    for day in range(1, 11):
        session_date = f"2026-07-{day:02d}"
        baseline, relative = indicator.update(session_date, "09:15:00", 100)
        assert baseline is None
        assert relative is None

    # The current session is compared against the ten completed prior sessions.
    baseline, relative = indicator.update("2026-07-11", "09:15:00", 200)
    assert baseline == pytest.approx(100.0)
    assert relative == pytest.approx(2.0)
