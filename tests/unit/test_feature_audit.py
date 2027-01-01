"""Autonomous adversarial audit, R8/R9, seeded fuzzing, and clone-isolation tests."""

from __future__ import annotations

import math
import random
import statistics
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from fuzzy_journey.data.canonical.models import CanonicalCandle
from fuzzy_journey.data.validation.candles import ExchangeCalendar
from fuzzy_journey.data.validation.schedules import SessionSchedule
from fuzzy_journey.features import (
    FeatureConfig,
    FeatureEngine,
    FeatureInputError,
    SessionContext,
    compute_feature_batch,
    compute_features,
)
from fuzzy_journey.features.indicators import (
    EMAIndicator,
    RealizedVolatilityIndicator,
    ReturnsIndicator,
    RollingVolumeIndicator,
    SessionVWAPProxyIndicator,
    VolatilityRegimeIndicator,
    WilderATRIndicator,
    WilderRSIIndicator,
)

IST = ZoneInfo("Asia/Kolkata")


def _candle(
    dt_ist: datetime,
    open_: float = 100.0,
    high: float = 101.0,
    low: float = 99.0,
    close: float = 100.5,
    volume: int = 100,
    *,
    bar_start_str: str | None = None,
    bar_end_str: str | None = None,
    source_record_index: int = 0,
) -> CanonicalCandle:
    start_utc = dt_ist.astimezone(UTC)
    end_utc = start_utc + timedelta(minutes=5)
    return CanonicalCandle(
        exchange="NSE",
        segment="NSE_EQ",
        instrument_key="NSE_EQ|INE002A01018",
        trading_symbol="RELIANCE",
        interval="5m",
        bar_start_utc=bar_start_str or start_utc.isoformat(),
        bar_end_utc=bar_end_str or end_utc.isoformat(),
        exchange_local_date=dt_ist.date().isoformat(),
        exchange_local_time=dt_ist.time().isoformat(),
        original_source_timestamp=dt_ist.isoformat(),
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=volume,
        open_interest=0,
        session_class="continuous",
        session_classification_version="2.0",
        session_schedule_id="nse_eq_pre_cas_v2",
        cas_eligible_status="not_eligible",
        historical_cas_eligibility_status="NOT_APPLICABLE",
        provider="upstox",
        source_raw_sha256="a" * 64,
        source_record_index=source_record_index,
        ingested_at_utc="2027-01-01T00:00:00+00:00",
        corporate_action_adjustment_status="unconfirmed",
        normalization_version="1.0",
    )


def _session_bars(day: date) -> list[CanonicalCandle]:
    start = datetime.combine(day, time(9, 15), tzinfo=IST)
    return [_candle(start + timedelta(minutes=5 * i), source_record_index=i) for i in range(75)]


# ---------------------------------------------------------------------------
# R8: Observed candles must never exceed session_complete_as_of_utc
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_r8_rejects_candles_beyond_as_of_across_all_entry_points() -> None:
    mon = date(2026, 7, 6)
    as_of_utc = datetime(2026, 7, 6, 4, 15, tzinfo=UTC)  # 09:45 IST (09:40-09:45 bar just closed)
    ctx = SessionContext(
        calendar=ExchangeCalendar(known_trading_dates=frozenset({mon})),
        expected_from_date=mon,
        expected_to_date=mon,
        session_complete_as_of_utc=as_of_utc,
    )

    on_boundary = _candle(datetime(2026, 7, 6, 9, 40, tzinfo=IST))  # ends 09:45 IST == as_of
    past_boundary = _candle(datetime(2026, 7, 6, 9, 45, tzinfo=IST))  # ends 09:50 IST > as_of
    past_boundary_z = _candle(
        datetime(2026, 7, 6, 9, 50, tzinfo=IST),
        bar_start_str="2026-07-06T04:20:00Z",
        bar_end_str="2026-07-06T04:25:00Z",
    )

    # Exact boundary is accepted and never appears in future_pending_slots.
    ok_res = compute_feature_batch((on_boundary,), session_context=ctx)
    assert ok_res.summary.output_count == 1
    assert ok_res.records[0].available_at_utc == as_of_utc.isoformat()
    assert "2026-07-06T09:40:00+05:30" not in (
        ok_res.summary.session_completeness.sessions[0].future_pending_slots
    )

    # Beyond boundary rejected across compute_features, compute_feature_batch, FeatureEngine.step.
    with pytest.raises(FeatureInputError, match="exceeds session_complete_as_of_utc"):
        compute_features((past_boundary,), session_context=ctx)
    with pytest.raises(FeatureInputError, match="exceeds session_complete_as_of_utc"):
        compute_feature_batch((past_boundary_z,), session_context=ctx)

    engine = FeatureEngine(session_context=ctx)
    r0 = engine.step(on_boundary)
    with pytest.raises(FeatureInputError, match="exceeds session_complete_as_of_utc"):
        engine.step(past_boundary)
    assert engine.build_summary().output_count == 1
    assert engine.build_summary() == ok_res.summary
    assert r0 == ok_res.records[0]


# ---------------------------------------------------------------------------
# R9: Pre-open / in-progress / missing-session lifecycle distinctions
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_r9_zero_observed_and_multi_day_session_lifecycle_states() -> None:
    mon = date(2026, 7, 6)
    tue = date(2026, 7, 7)
    wed = date(2026, 7, 8)
    cal = ExchangeCalendar(known_trading_dates=frozenset({mon}))

    # 1. Pre-open (08:00 IST): 0 elapsed, 75 future -> PRE_OPEN, not MISSING_SESSION.
    pre_open = compute_feature_batch(
        (),
        session_context=SessionContext(
            calendar=cal,
            expected_from_date=mon,
            expected_to_date=mon,
            session_complete_as_of_utc=datetime(2026, 7, 6, 2, 30, tzinfo=UTC),
        ),
    )
    sp = pre_open.summary.session_completeness.sessions[0]
    assert sp.status == "PRE_OPEN"
    assert pre_open.summary.session_completeness.status == "PRE_OPEN"
    assert pre_open.summary.session_completeness.missing_trading_dates == ()
    assert len(sp.future_pending_slots) == 75

    # 2. At exact open (09:15 IST): first bar not completed yet -> still PRE_OPEN.
    at_open = compute_feature_batch(
        (),
        session_context=SessionContext(
            calendar=cal,
            expected_from_date=mon,
            expected_to_date=mon,
            session_complete_as_of_utc=datetime(2026, 7, 6, 3, 45, tzinfo=UTC),
        ),
    )
    assert at_open.summary.session_completeness.sessions[0].status == "PRE_OPEN"

    # 3. In-progress (09:45 IST), 0 observed -> IN_PROGRESS_INCOMPLETE (NOT MISSING_SESSION).
    in_prog_empty = compute_feature_batch(
        (),
        session_context=SessionContext(
            calendar=cal,
            expected_from_date=mon,
            expected_to_date=mon,
            session_complete_as_of_utc=datetime(2026, 7, 6, 4, 15, tzinfo=UTC),
        ),
    )
    si = in_prog_empty.summary.session_completeness.sessions[0]
    assert si.status == "IN_PROGRESS_INCOMPLETE"
    assert len(si.missing_opening_slots) == 6
    assert len(si.future_pending_slots) == 69
    assert (
        si.observed_slot_count + len(si.missing_opening_slots) + len(si.future_pending_slots) == 75
    )
    assert in_prog_empty.summary.session_completeness.missing_trading_dates == ()

    # 4. 15:29:59 IST (1 second before final bar closes): still NOT MISSING_SESSION.
    almost_done = compute_feature_batch(
        (),
        session_context=SessionContext(
            calendar=cal,
            expected_from_date=mon,
            expected_to_date=mon,
            session_complete_as_of_utc=datetime(2026, 7, 6, 9, 59, 59, tzinfo=UTC),
        ),
    )
    sa = almost_done.summary.session_completeness.sessions[0]
    assert sa.status == "IN_PROGRESS_INCOMPLETE"
    assert len(sa.missing_opening_slots) == 74
    assert len(sa.future_pending_slots) == 1
    assert almost_done.summary.session_completeness.missing_trading_dates == ()

    # 5. Completed session (15:30 IST), 0 observed -> MISSING_SESSION.
    done_empty = compute_feature_batch(
        (),
        session_context=SessionContext(
            calendar=cal,
            expected_from_date=mon,
            expected_to_date=mon,
            session_complete_as_of_utc=datetime(2026, 7, 6, 10, 0, tzinfo=UTC),
        ),
    )
    sd = done_empty.summary.session_completeness.sessions[0]
    assert sd.status == "MISSING_SESSION"
    assert done_empty.summary.session_completeness.status == "MISSING_SESSIONS"
    assert done_empty.summary.session_completeness.missing_trading_dates == ("2026-07-06",)

    # 6. Multi-day as-of (Tue 09:45 IST): Mon COMPLETE, Tue IN_PROGRESS_INCOMPLETE, Wed PRE_OPEN.
    multi_res = compute_feature_batch(
        _session_bars(mon),
        session_context=SessionContext(
            calendar=ExchangeCalendar(known_trading_dates=frozenset({mon, tue, wed})),
            expected_from_date=mon,
            expected_to_date=wed,
            session_complete_as_of_utc=datetime(2026, 7, 7, 4, 15, tzinfo=UTC),
        ),
    )
    statuses = {
        s.exchange_local_date: s.status for s in multi_res.summary.session_completeness.sessions
    }
    assert statuses == {
        "2026-07-06": "COMPLETE",
        "2026-07-07": "IN_PROGRESS_INCOMPLETE",
        "2026-07-08": "PRE_OPEN",
    }
    assert multi_res.summary.session_completeness.missing_trading_dates == ()


# ---------------------------------------------------------------------------
# H1 / H16 / H24: SessionContext special-session schedule validation
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_h1_h16_h24_session_context_rejects_bad_special_schedules_and_bounds() -> None:
    sun = date(2026, 7, 5)
    # Effective window excludes key date.
    wrong_date = SessionSchedule(
        "bad_date_v1",
        "1.0",
        date(2026, 11, 1),
        date(2026, 11, 1),
        "test",
        "special_override",
        time(18, 15),
        time(19, 10),
    )
    with pytest.raises(ValueError, match="effective_from"):
        SessionContext(special_schedules={sun: wrong_date})

    # Off-grid start/end.
    off_grid = SessionSchedule(
        "off_grid_v1", "1.0", sun, sun, "test", "special_override", time(18, 17), time(19, 10)
    )
    with pytest.raises(ValueError, match="5-minute bar-start grid"):
        SessionContext(special_schedules={sun: off_grid})

    # Timezone-aware time object.
    aware = SessionSchedule(
        "aware_v1",
        "1.0",
        sun,
        sun,
        "test",
        "special_override",
        time(18, 15, tzinfo=UTC),
        time(19, 10, tzinfo=UTC),
    )
    with pytest.raises(ValueError, match="naive IST local times"):
        SessionContext(special_schedules={sun: aware})

    # Blank schedule_id/version.
    blank_id = SessionSchedule(
        "  ", "1.0", sun, sun, "test", "special_override", time(18, 15), time(19, 10)
    )
    with pytest.raises(ValueError, match="non-empty"):
        SessionContext(special_schedules={sun: blank_id})

    # ExchangeCalendar.special_sessions inverted and off-grid.
    with pytest.raises(ValueError, match="not precede its start"):
        SessionContext(
            calendar=ExchangeCalendar(special_sessions={sun: (time(19, 0), time(18, 0))})
        )
    with pytest.raises(ValueError, match="5-minute bar-start grid"):
        SessionContext(
            calendar=ExchangeCalendar(special_sessions={sun: (time(18, 17), time(19, 10))})
        )


# ---------------------------------------------------------------------------
# H3a / H3b / H11: Provenance consistency and UTC canonical digest
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_h3_contradictory_record_and_summary_invariants_rejected() -> None:
    batch = compute_feature_batch(_session_bars(date(2026, 7, 6))[:3])
    rec = batch.records[0]
    summary = batch.summary

    with pytest.raises(ValueError, match="series_bar_count"):
        replace(rec, series_bar_count=0)
    with pytest.raises(ValueError, match="vwap_session_bar_count"):
        replace(rec, vwap_session_bar_count=99)
    with pytest.raises(ValueError, match="burn_in_ready"):
        replace(rec, burn_in_ready=True)
    with pytest.raises(ValueError, match="burn_in_status"):
        replace(rec, burn_in_status="READY")
    with pytest.raises(ValueError, match="vwap_session_missing_slots_so_far"):
        replace(rec, vwap_session_missing_slots_so_far=-1)

    with pytest.raises(ValueError, match="output_count"):
        replace(summary, output_count=99)
    with pytest.raises(ValueError, match="intraday_gap_count"):
        replace(summary, intraday_gap_count=5)
    with pytest.raises(ValueError, match="calendar_validation_status"):
        replace(summary, calendar_validation_status="VALIDATED")


@pytest.mark.unit
def test_h11_equivalent_utc_timestamp_spellings_produce_identical_series_digest() -> None:
    b_offset = _candle(
        datetime(2026, 7, 6, 9, 15, tzinfo=IST),
        bar_start_str="2026-07-06T03:45:00+00:00",
        bar_end_str="2026-07-06T03:50:00+00:00",
    )
    b_z = _candle(
        datetime(2026, 7, 6, 9, 15, tzinfo=IST),
        bar_start_str="2026-07-06T03:45:00Z",
        bar_end_str="2026-07-06T03:50:00Z",
    )
    r_offset = compute_features((b_offset,))[0]
    r_z = compute_features((b_z,))[0]
    assert r_offset.series_input_digest == r_z.series_input_digest
    assert r_z.bar_start_utc == "2026-07-06T03:45:00Z"


# ---------------------------------------------------------------------------
# Deterministic seeded fuzzing, clone isolation, and independent reference check
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_seeded_fuzz_invariants_no_lookahead_and_independent_formulas() -> None:
    rng = random.Random(20270101)  # noqa: S311 - deterministic non-crypto test fuzz seed
    candles: list[CanonicalCandle] = []
    day = date(2026, 5, 4)  # Monday
    price = 1500.0
    idx = 0
    while len(candles) < 160:
        while day.weekday() >= 5:
            day += timedelta(days=1)
        slot = 0
        while slot < 75 and len(candles) < 160:
            # Random gaps (~10% skip chance) and zero-volume bars (~8%).
            if slot > 0 and rng.random() < 0.10:
                slot += rng.randint(1, 2)
                continue
            dt_ist = datetime.combine(day, time(9, 15), tzinfo=IST) + timedelta(minutes=5 * slot)
            drift = rng.uniform(-0.015, 0.015)
            open_p = round(max(1.0, price * (1.0 + rng.uniform(-0.004, 0.004))), 2)
            close_p = round(max(1.0, open_p * (1.0 + drift)), 2)
            high_p = round(max(open_p, close_p) * (1.0 + rng.uniform(0.0, 0.008)), 2)
            low_p = round(max(0.5, min(open_p, close_p) * (1.0 - rng.uniform(0.0, 0.008))), 2)
            vol = 0 if rng.random() < 0.08 else rng.randint(10, 50000)
            candles.append(
                _candle(dt_ist, open_p, high_p, low_p, close_p, vol, source_record_index=idx)
            )
            price = close_p
            idx += 1
            slot += 1
        day += timedelta(days=1)

    cfg = FeatureConfig()
    batch = compute_feature_batch(candles, config=cfg)
    records = batch.records
    assert len(records) == len(candles)
    assert batch.summary.output_count == batch.summary.input_count == len(candles)
    assert batch.summary.intraday_gap_count == len(batch.summary.intraday_gaps)

    prev_date: str | None = None
    closes: list[float] = []
    vols: list[int] = []
    log_r1: list[float] = []
    cum_tpv = 0.0
    cum_v = 0
    for i, (c, r) in enumerate(zip(candles, records, strict=True)):
        assert r.available_at_utc == c.bar_end_utc
        assert r.series_bar_count == i + 1
        assert r.vwap_session_bar_count <= r.series_bar_count
        assert r.burn_in_ready == (r.series_bar_count >= cfg.effective_min_burn_in_bars)
        if r.exchange_local_date != prev_date:
            assert r.vwap_session_bar_count == 1
            cum_tpv = 0.0
            cum_v = 0
            prev_date = r.exchange_local_date
        if c.volume > 0:
            cum_tpv += ((c.high + c.low + c.close) / 3.0) * c.volume
            cum_v += c.volume
        expected_vwap = None if cum_v == 0 else cum_tpv / cum_v
        if expected_vwap is None:
            assert r.session_vwap_proxy is None
        else:
            assert r.session_vwap_proxy == pytest.approx(expected_vwap, rel=1e-12)

        closes.append(c.close)
        vols.append(c.volume)
        if i >= 1:
            log_r1.append(math.log(closes[i] / closes[i - 1]))
            assert r.pct_returns[1] == pytest.approx(closes[i] / closes[i - 1] - 1.0, rel=1e-12)
            assert r.log_returns[1] == pytest.approx(log_r1[-1], rel=1e-12)
        if r.rsi is not None:
            assert 0.0 <= r.rsi <= 100.0
        if r.atr is not None:
            assert r.atr >= 0.0
        if len(vols) >= 20:
            assert r.volume_sma == pytest.approx(sum(vols[-20:]) / 20.0, rel=1e-12)
        if len(vols) >= 21:
            prev_mean = sum(vols[-21:-1]) / 20.0
            if prev_mean == 0.0:
                assert r.relative_volume is None
            else:
                assert r.relative_volume == pytest.approx(vols[-1] / prev_mean, rel=1e-12)
        if len(log_r1) >= 20:
            assert r.realized_volatility == pytest.approx(statistics.stdev(log_r1[-20:]), rel=1e-12)
        if r.ema_alignment is not None:
            e9, e20, e50 = r.ema_by_period[9], r.ema_by_period[20], r.ema_by_period[50]
            assert e9 is not None and e20 is not None and e50 is not None
            if e9 > e20 > e50:
                assert r.ema_alignment == "UP"
            elif e9 < e20 < e50:
                assert r.ema_alignment == "DOWN"
            else:
                assert r.ema_alignment == "MIXED"

    # Random prefix invariance.
    cutoff = 97
    assert compute_features(candles[:cutoff], config=cfg) == records[:cutoff]


@pytest.mark.unit
def test_all_indicator_clones_are_strictly_independent() -> None:
    rng = random.Random(20270102)  # noqa: S311 - deterministic non-crypto test fuzz seed
    ema, rsi, atr = EMAIndicator(9), WilderRSIIndicator(14), WilderATRIndicator(14)
    vwap, vol = SessionVWAPProxyIndicator(), RollingVolumeIndicator(5, 5)
    ret, rv, regime = (
        ReturnsIndicator((1, 3)),
        RealizedVolatilityIndicator(5),
        VolatilityRegimeIndicator(5),
    )

    for i in range(25):
        c = 100.0 + rng.uniform(-5.0, 5.0)
        h = c + rng.uniform(0.1, 2.0)
        lo = max(1.0, c - rng.uniform(0.1, 2.0))
        v = rng.randint(10, 500)
        d = "2026-07-06" if i < 12 else "2026-07-07"
        ema.update(c)
        rsi.update(c)
        atr.update(h, lo, c)
        vwap.update(d, h, lo, c, v)
        vol.update(v)
        ret.update(c)
        rv_val = rv.update(c)
        regime.update(rv_val)

    c_ema, c_rsi, c_atr = ema.clone(), rsi.clone(), atr.clone()
    c_vwap, c_vol = vwap.clone(), vol.clone()
    c_ret, c_rv, c_regime = ret.clone(), rv.clone(), regime.clone()

    # Save baseline future trajectory on the clones, then hammer originals with shocks.
    tail = [(110.0 + i, 113.0 + i, 108.0 + i, 300 + i * 25, "2026-07-07") for i in range(10)]
    twin_ema, twin_rsi, twin_atr = c_ema.clone(), c_rsi.clone(), c_atr.clone()
    twin_vwap, twin_vol = c_vwap.clone(), c_vol.clone()
    twin_ret, twin_rv, twin_regime = c_ret.clone(), c_rv.clone(), c_regime.clone()

    for _ in range(5):
        ema.update(9999.0)
        rsi.update(9999.0)
        atr.update(10000.0, 1.0, 9999.0)
        vwap.update("2026-07-09", 10000.0, 1.0, 9999.0, 999999)
        vol.update(999999)
        ret.update(9999.0)
        regime.update(rv.update(9999.0))

    for cc, hh, ll, vv, dd in tail:
        assert c_ema.update(cc) == twin_ema.update(cc)
        assert c_rsi.update(cc) == twin_rsi.update(cc)
        assert c_atr.update(hh, ll, cc) == twin_atr.update(hh, ll, cc)
        assert c_vwap.update(dd, hh, ll, cc, vv) == twin_vwap.update(dd, hh, ll, cc, vv)
        assert c_vol.update(vv) == twin_vol.update(vv)
        assert c_ret.update(cc) == twin_ret.update(cc)
        rv_a = c_rv.update(cc)
        rv_b = twin_rv.update(cc)
        assert rv_a == rv_b
        assert c_regime.update(rv_a) == twin_regime.update(rv_b)
