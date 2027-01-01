"""Regression tests for Phase 3.1 integrity remediation (F1, F2, F3, F4, F11)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from fuzzy_journey.data.canonical.models import CanonicalCandle
from fuzzy_journey.data.validation.candles import ExchangeCalendar
from fuzzy_journey.data.validation.schedules import SessionSchedule
from fuzzy_journey.features import (
    BURN_IN_POLICY_VERSION,
    CALENDAR_NOT_ASSESSED_WARNING,
    CONFIG_HASH_VERSION,
    FEATURE_ENGINE_VERSION,
    FEATURE_SCHEMA_VERSION,
    MISSING_SESSION_WARNING,
    SERIES_BURN_IN_INCOMPLETE_WARNING,
    SERIES_DIGEST_VERSION,
    SESSION_VWAP_PROXY_PARTIAL_WARNING,
    FeatureConfig,
    FeatureEngine,
    FeatureInputError,
    SessionContext,
    compute_feature_batch,
    compute_features,
)

IST = ZoneInfo("Asia/Kolkata")


def _candle(
    bar_start_ist: datetime,
    open_: float = 100.0,
    high: float = 101.0,
    low: float = 99.0,
    close: float = 100.5,
    volume: int = 100,
    *,
    session_schedule_id: str = "nse_eq_pre_cas_v2",
    session_classification_version: str = "2.0",
    source_raw_sha256: str = "a" * 64,
    source_record_index: int = 0,
    trading_symbol: str | None = "RELIANCE",
    open_interest: int | None = 0,
) -> CanonicalCandle:
    start_utc = bar_start_ist.astimezone(UTC)
    end_utc = start_utc + timedelta(minutes=5)
    return CanonicalCandle(
        exchange="NSE",
        segment="NSE_EQ",
        instrument_key="NSE_EQ|INE002A01018",
        trading_symbol=trading_symbol,
        interval="5m",
        bar_start_utc=start_utc.isoformat(),
        bar_end_utc=end_utc.isoformat(),
        exchange_local_date=bar_start_ist.date().isoformat(),
        exchange_local_time=bar_start_ist.time().isoformat(),
        original_source_timestamp=bar_start_ist.isoformat(),
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=volume,
        open_interest=open_interest,
        session_class="continuous",
        session_classification_version=session_classification_version,
        session_schedule_id=session_schedule_id,
        cas_eligible_status="not_eligible",
        historical_cas_eligibility_status="NOT_APPLICABLE",
        provider="upstox",
        source_raw_sha256=source_raw_sha256,
        source_record_index=source_record_index,
        ingested_at_utc="2027-01-01T00:00:00+00:00",
        corporate_action_adjustment_status="unconfirmed",
        normalization_version="1.0",
    )


def _full_session(
    trading_date: date,
    *,
    start: time = time(9, 15),
    end: time = time(15, 25),
    base_close: float = 100.0,
    schedule_id: str = "nse_eq_pre_cas_v2",
    schedule_version: str = "2.0",
) -> list[CanonicalCandle]:
    current = datetime.combine(trading_date, start, tzinfo=IST)
    stop = datetime.combine(trading_date, end, tzinfo=IST)
    candles: list[CanonicalCandle] = []
    idx = 0
    while current <= stop:
        c = base_close + idx * 0.1
        candles.append(
            _candle(
                current,
                open_=c,
                high=c + 1.0,
                low=max(0.01, c - 1.0),
                close=c,
                volume=100 + idx,
                session_schedule_id=schedule_id,
                session_classification_version=schedule_version,
                source_record_index=idx,
            )
        )
        current += timedelta(minutes=5)
        idx += 1
    return candles


def _multi_day_bars(start_date: date, count: int) -> list[CanonicalCandle]:
    """Generate ``count`` ordinary weekday pre-CAS 5m bars starting at ``start_date``."""
    day = start_date
    out: list[CanonicalCandle] = []
    while len(out) < count:
        while day.weekday() >= 5:
            day += timedelta(days=1)
        for candle in _full_session(day, base_close=100.0 + len(out) * 0.05):
            out.append(candle)
            if len(out) >= count:
                break
        day += timedelta(days=1)
    return out


# ---------------------------------------------------------------------------
# F1 — Series lineage and minimum burn-in policy
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_f1_series_digest_tracks_canonical_history_not_raw_file() -> None:
    base = _full_session(date(2026, 7, 1))[:10]
    refetched = [
        replace(
            c,
            source_raw_sha256="f" * 64,
            source_record_index=idx + 99,
            ingested_at_utc="2027-02-01T00:00:00+00:00",
            trading_symbol="RELIANCE-RENAMED",
        )
        for idx, c in enumerate(base)
    ]

    r_base = compute_features(base)
    r_refetch = compute_features(refetched)

    assert [r.series_input_digest for r in r_base] == [r.series_input_digest for r in r_refetch]
    assert [r.series_start_utc for r in r_base] == [r.series_start_utc for r in r_refetch]
    assert [r.series_bar_count for r in r_base] == list(range(1, 11))
    assert r_base[0].series_digest_version == SERIES_DIGEST_VERSION
    # Raw-file provenance remains preserved separately.
    assert r_base[-1].source_raw_sha256 != r_refetch[-1].source_raw_sha256
    assert r_base[-1].source_record_index != r_refetch[-1].source_record_index

    # Mutating historical bar 2 changes digest at bar 2 and every subsequent bar only.
    modified = list(base)
    modified[2] = replace(modified[2], close=modified[2].close + 0.5, high=modified[2].high + 0.5)
    r_mod = compute_features(modified)
    assert r_mod[0].series_input_digest == r_base[0].series_input_digest
    assert r_mod[1].series_input_digest == r_base[1].series_input_digest
    assert r_mod[2].series_input_digest != r_base[2].series_input_digest
    assert r_mod[-1].series_input_digest != r_base[-1].series_input_digest

    # Appending future candles never alters prior lineage.
    r_ext = compute_features(_full_session(date(2026, 7, 1))[:15])
    assert r_ext[:10] == r_base


@pytest.mark.unit
def test_f1_burn_in_readiness_distinct_from_first_non_null_and_history_length() -> None:
    cfg = FeatureConfig()
    assert cfg.effective_min_burn_in_bars == 250
    assert cfg.burn_in_policy_version == BURN_IN_POLICY_VERSION

    bars = _multi_day_bars(date(2026, 6, 1), 260)
    full_records = compute_features(bars, config=cfg)

    # Bar 50 (idx 49): EMA50 becomes non-null, but burn-in is NOT ready (50 < 250).
    assert full_records[49].ema_by_period[50] is not None
    assert full_records[49].burn_in_ready is False
    assert full_records[49].burn_in_status == "BURNING_IN"
    assert SERIES_BURN_IN_INCOMPLETE_WARNING in full_records[49].warnings

    # Bar 81 (idx 80): volatility_regime becomes non-null, still burning in (< 250).
    assert full_records[80].volatility_regime is not None
    assert full_records[80].burn_in_ready is False

    # Bar 249 (idx 248): still burning in; Bar 250 (idx 249): READY.
    assert full_records[248].burn_in_ready is False
    assert full_records[249].burn_in_ready is True
    assert full_records[249].burn_in_status == "READY"
    assert SERIES_BURN_IN_INCOMPLETE_WARNING not in full_records[249].warnings

    # Same ending candle computed from shorter history (last 50 bars) yields different
    # lineage, bar count, burn-in status, and series_start_utc than full 260-bar history.
    short_records = compute_features(bars[-50:], config=cfg)
    assert full_records[-1].bar_start_utc == short_records[-1].bar_start_utc
    assert full_records[-1].series_bar_count == 260
    assert short_records[-1].series_bar_count == 50
    assert full_records[-1].series_start_utc != short_records[-1].series_start_utc
    assert full_records[-1].series_input_digest != short_records[-1].series_input_digest
    assert full_records[-1].burn_in_ready is True
    assert short_records[-1].burn_in_ready is False

    # Deterministic replay matches identically.
    assert compute_features(bars, config=cfg) == full_records

    # VWAP session lineage resets on the new trading date while series_bar_count continues.
    day_reset_idx = next(
        i
        for i in range(1, len(full_records))
        if full_records[i].exchange_local_date != full_records[i - 1].exchange_local_date
    )
    assert full_records[day_reset_idx].vwap_session_bar_count == 1
    assert full_records[day_reset_idx].vwap_session_start_utc == (
        full_records[day_reset_idx].bar_start_utc
    )
    assert full_records[day_reset_idx].series_bar_count == day_reset_idx + 1


# ---------------------------------------------------------------------------
# F2 — 5-minute grid alignment & versioned session validation
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_f2_rejects_off_grid_weekend_holiday_out_of_session_and_bad_schedule() -> None:
    wed = date(2026, 7, 1)
    sun = date(2026, 7, 5)

    # Off-grid minute and off-grid seconds.
    with pytest.raises(FeatureInputError, match="not aligned"):
        compute_features((_candle(datetime(2026, 7, 1, 9, 17, tzinfo=IST)),))
    with pytest.raises(FeatureInputError, match="not aligned"):
        compute_features((_candle(datetime(2026, 7, 1, 9, 15, 30, tzinfo=IST)),))

    # Sunday bar rejected without special-session schedule.
    with pytest.raises(FeatureInputError, match="weekend"):
        compute_features((_candle(datetime(2026, 7, 5, 10, 0, tzinfo=IST)),))

    # Out-of-session bar rejected under built-in schedule.
    with pytest.raises(FeatureInputError, match="outside continuous session"):
        compute_features((_candle(datetime(2026, 7, 1, 3, 0, tzinfo=IST)),))
    with pytest.raises(FeatureInputError, match="outside continuous session"):
        compute_features((_candle(datetime(2026, 7, 1, 15, 30, tzinfo=IST)),))

    # Wrong schedule effective window and wrong schedule version rejected.
    with pytest.raises(FeatureInputError, match="exceeds effective_to"):
        compute_features(
            (
                _candle(
                    datetime(2026, 12, 1, 9, 15, tzinfo=IST),
                    session_schedule_id="nse_eq_pre_cas_v2",
                ),
            )
        )
    with pytest.raises(FeatureInputError, match="unsupported session_classification_version"):
        compute_features(
            (
                _candle(
                    datetime(2026, 7, 1, 9, 15, tzinfo=IST),
                    session_classification_version="9.9",
                ),
            )
        )
    with pytest.raises(FeatureInputError, match="requires an explicit special-session"):
        compute_features(
            (
                _candle(
                    datetime(2026, 7, 5, 18, 15, tzinfo=IST),
                    session_schedule_id="special_session_override_v2",
                ),
            )
        )

    # Holiday & closed-date rejection under trusted calendar.
    holiday_ctx = SessionContext(
        calendar=ExchangeCalendar(
            holidays=frozenset({wed}),
            calendar_complete=True,
        )
    )
    with pytest.raises(FeatureInputError, match="closed/holiday"):
        compute_features(
            (_candle(datetime(2026, 7, 1, 9, 15, tzinfo=IST)),), session_context=holiday_ctx
        )

    known_ctx = SessionContext(
        calendar=ExchangeCalendar(known_trading_dates=frozenset({date(2026, 7, 2)}))
    )
    with pytest.raises(FeatureInputError, match="not in known_trading_dates"):
        compute_features(
            (_candle(datetime(2026, 7, 1, 9, 15, tzinfo=IST)),), session_context=known_ctx
        )
    with pytest.raises(FeatureInputError, match="not in known_trading_dates"):
        compute_features(
            (_candle(datetime(2026, 7, 5, 10, 0, tzinfo=IST)),), session_context=known_ctx
        )

    # Legitimate Sunday special session passes ONLY with explicit versioned schedule.
    muhurat = SessionSchedule(
        schedule_id="nse_eq_muhurat_test_v1",
        version="1.0",
        effective_from=sun,
        effective_to=sun,
        source="Test fixture special session.",
        cas_applicability="special_override",
        continuous_start=time(18, 15),
        continuous_end=time(19, 10),
    )
    special_ctx = SessionContext(
        calendar=ExchangeCalendar(calendar_complete=True),
        special_schedules={sun: muhurat},
    )
    special_bar = _candle(
        datetime(2026, 7, 5, 18, 15, tzinfo=IST),
        session_schedule_id="nse_eq_muhurat_test_v1",
        session_classification_version="1.0",
    )
    recs = compute_features((special_bar,), session_context=special_ctx)
    assert recs[0].calendar_validation_status == "VALIDATED"
    assert recs[0].session_schedule_id == "nse_eq_muhurat_test_v1"

    # Outside that special session window is still rejected.
    with pytest.raises(FeatureInputError, match="outside continuous window"):
        compute_features(
            (
                _candle(
                    datetime(2026, 7, 5, 19, 15, tzinfo=IST),
                    session_schedule_id="nse_eq_muhurat_test_v1",
                    session_classification_version="1.0",
                ),
            ),
            session_context=special_ctx,
        )

    # Without trusted calendar, status is honestly NOT_ASSESSED.
    unassessed = compute_feature_batch((_candle(datetime(2026, 7, 1, 9, 15, tzinfo=IST)),))
    assert unassessed.summary.calendar_validation_status == "NOT_ASSESSED"
    assert CALENDAR_NOT_ASSESSED_WARNING in unassessed.summary.warnings
    assert CALENDAR_NOT_ASSESSED_WARNING in unassessed.records[0].warnings


# ---------------------------------------------------------------------------
# F3 — Expected-slot session completeness
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_f3_session_completeness_all_scenarios() -> None:
    mon = date(2026, 7, 6)
    tue = date(2026, 7, 7)
    wed = date(2026, 7, 8)
    mon_ctx = SessionContext(
        calendar=ExchangeCalendar(known_trading_dates=frozenset({mon})),
        expected_from_date=mon,
        expected_to_date=mon,
    )

    # 1. Complete session (75 bars).
    mon_bars = _full_session(mon)
    complete = compute_feature_batch(mon_bars, session_context=mon_ctx)
    assert complete.summary.session_completeness.status == "COMPLETE"
    s0 = complete.summary.session_completeness.sessions[0]
    assert s0.expected_slot_count == 75
    assert s0.observed_slot_count == 75
    assert s0.missing_opening_slots == ()
    assert s0.missing_interior_slots == ()
    assert s0.missing_closing_slots == ()
    assert SESSION_VWAP_PROXY_PARTIAL_WARNING not in complete.summary.warnings

    # 2. Missing opening bars (drop first 3: 09:15, 09:20, 09:25).
    open_missing = compute_feature_batch(mon_bars[3:], session_context=mon_ctx)
    so = open_missing.summary.session_completeness.sessions[0]
    assert so.status == "INCOMPLETE"
    assert len(so.missing_opening_slots) == 3
    assert so.missing_interior_slots == ()
    assert so.missing_closing_slots == ()
    assert open_missing.records[0].vwap_session_opening_gap is True
    assert open_missing.records[0].vwap_session_missing_slots_so_far == 3
    assert open_missing.records[0].vwap_session_completeness_so_far == "PARTIAL_SO_FAR"
    assert SESSION_VWAP_PROXY_PARTIAL_WARNING in open_missing.records[0].warnings
    assert SESSION_VWAP_PROXY_PARTIAL_WARNING in open_missing.summary.warnings

    # 3. Missing interior bars (drop indices 5, 6 -> 09:40, 09:45).
    interior_bars = [*mon_bars[:5], *mon_bars[7:]]
    interior = compute_feature_batch(interior_bars, session_context=mon_ctx)
    si = interior.summary.session_completeness.sessions[0]
    assert si.status == "INCOMPLETE"
    assert si.missing_opening_slots == ()
    assert len(si.missing_interior_slots) == 2
    assert si.missing_closing_slots == ()
    # No look-ahead: bar 4 (09:35) is COMPLETE_SO_FAR; bar 5 (09:50) is PARTIAL_SO_FAR.
    assert interior.records[4].vwap_session_completeness_so_far == "COMPLETE_SO_FAR"
    assert interior.records[5].vwap_session_completeness_so_far == "PARTIAL_SO_FAR"
    assert interior.records[5].vwap_session_missing_slots_so_far == 2

    # 4. Missing closing bars (drop final 4 bars).
    closing = compute_feature_batch(mon_bars[:-4], session_context=mon_ctx)
    sc = closing.summary.session_completeness.sessions[0]
    assert sc.status == "INCOMPLETE"
    assert sc.missing_opening_slots == ()
    assert sc.missing_interior_slots == ()
    assert len(sc.missing_closing_slots) == 4
    # Causal record at 09:15 stays COMPLETE_SO_FAR (no future closing-gap leakage!).
    assert closing.records[0].vwap_session_completeness_so_far == "COMPLETE_SO_FAR"
    assert SESSION_VWAP_PROXY_PARTIAL_WARNING in closing.summary.warnings

    # 5. Entirely absent Tuesday between Monday and Wednesday.
    mw_ctx = SessionContext(
        calendar=ExchangeCalendar(known_trading_dates=frozenset({mon, tue, wed})),
        expected_from_date=mon,
        expected_to_date=wed,
        quarantined_slots_by_date={tue: ("2026-07-07T09:15:00+05:30",)},
    )
    mw = compute_feature_batch([*mon_bars, *_full_session(wed)], session_context=mw_ctx)
    assert mw.summary.session_completeness.status == "MISSING_SESSIONS"
    assert mw.summary.session_completeness.missing_trading_dates == ("2026-07-07",)
    assert MISSING_SESSION_WARNING in mw.summary.warnings
    tue_entry = next(
        s for s in mw.summary.session_completeness.sessions if s.exchange_local_date == "2026-07-07"
    )
    assert tue_entry.status == "MISSING_SESSION"
    assert tue_entry.observed_slot_count == 0
    assert tue_entry.quarantined_or_unclassified_slots == ("2026-07-07T09:15:00+05:30",)

    # 6. In-progress session: first 6 bars (09:15..09:40, last bar ends 09:45 IST = 04:15 UTC).
    as_of_utc = datetime(2026, 7, 6, 4, 15, tzinfo=UTC)
    live_ctx = SessionContext(
        calendar=ExchangeCalendar(known_trading_dates=frozenset({mon})),
        expected_from_date=mon,
        expected_to_date=mon,
        session_complete_as_of_utc=as_of_utc,
    )
    in_prog = compute_feature_batch(mon_bars[:6], session_context=live_ctx)
    sp = in_prog.summary.session_completeness.sessions[0]
    assert sp.status == "IN_PROGRESS"
    assert sp.missing_closing_slots == ()
    assert len(sp.future_pending_slots) == 69
    assert SESSION_VWAP_PROXY_PARTIAL_WARNING not in in_prog.summary.warnings

    # 7. Calendar unavailable -> NOT_ASSESSED (never falsely claims COMPLETE).
    no_cal = compute_feature_batch(mon_bars)
    assert no_cal.summary.session_completeness.status == "NOT_ASSESSED"
    assert no_cal.summary.session_completeness.sessions[0].status == "NOT_ASSESSED"


# ---------------------------------------------------------------------------
# F4 — Controlled version provenance & deterministic config hash
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_f4_controlled_versions_and_deterministic_config_hash() -> None:
    cfg_a = FeatureConfig()
    cfg_b = FeatureConfig(
        ema_periods=[9, 20, 50],  # type: ignore[arg-type]
        return_horizons=[1, 3, 6],  # type: ignore[arg-type]
    )
    assert cfg_a.config_hash == cfg_b.config_hash
    assert len(cfg_a.config_hash) == 64
    assert cfg_a.config_hash_version == CONFIG_HASH_VERSION
    assert cfg_a.feature_engine_version == FEATURE_ENGINE_VERSION
    assert cfg_a.feature_schema_version == FEATURE_SCHEMA_VERSION

    # Changing any behavior-affecting parameter changes config_hash.
    assert FeatureConfig(rsi_period=7).config_hash != cfg_a.config_hash
    assert FeatureConfig(min_burn_in_bars=120).config_hash != cfg_a.config_hash
    assert FeatureConfig(volatility_regime_low_percentile=20).config_hash != cfg_a.config_hash

    # Verify independent canonical SHA-256 computation.
    expected_payload = json.dumps(
        cfg_a.canonical_parameters(),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    assert cfg_a.config_hash == hashlib.sha256(expected_payload.encode("utf-8")).hexdigest()

    # Callers cannot spoof engine/schema/burn-in versions via constructor or mutation.
    with pytest.raises(TypeError):
        FeatureConfig(feature_engine_version="9.9")  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        FeatureConfig(feature_schema_version="9.9")  # type: ignore[call-arg]
    with pytest.raises(AttributeError):
        cfg_a.feature_engine_version = "9.9"  # type: ignore[misc]

    # Config hash survives serialization and replay.
    batch = compute_feature_batch(_full_session(date(2026, 7, 1))[:5], config=cfg_a)
    assert batch.summary.config_hash == cfg_a.config_hash
    assert batch.summary.to_dict()["config_hash"] == cfg_a.config_hash
    assert batch.records[0].config_hash == cfg_a.config_hash
    assert batch.records[0].to_dict()["config_hash"] == cfg_a.config_hash

    # Direct FeatureRecord forgery of engine/schema versions is rejected.
    with pytest.raises(ValueError, match="feature_engine_version"):
        replace(batch.records[0], feature_engine_version="spoofed")
    with pytest.raises(ValueError, match="feature_schema_version"):
        replace(batch.records[0], feature_schema_version="spoofed")


# ---------------------------------------------------------------------------
# F11 — Atomic FeatureEngine.step() and huge numeric edge cases
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_f11_atomic_step_recovers_after_injected_mid_calculation_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bars = _full_session(date(2026, 7, 1))[:8]
    baseline_engine = FeatureEngine()
    baseline_records = tuple(baseline_engine.step(b) for b in bars)
    baseline_summary = baseline_engine.build_summary()

    # Inject failures at multiple calculation boundaries after EMA/earlier indicators ran.
    for target_cls, method_name in (
        ("fuzzy_journey.features.indicators.rsi.WilderRSIIndicator", "update"),
        ("fuzzy_journey.features.indicators.vwap.SessionVWAPProxyIndicator", "update"),
        ("fuzzy_journey.features.indicators.volatility.VolatilityRegimeIndicator", "update"),
    ):
        engine = FeatureEngine()
        first_three = [engine.step(b) for b in bars[:3]]

        def _boom(*_args: object, **_kwargs: object) -> object:
            raise RuntimeError("injected calculation failure")

        # Resolve original callable cleanly before monkeypatching.
        module_name, cls_name = target_cls.rsplit(".", 1)
        mod = __import__(module_name, fromlist=[cls_name])
        cls = getattr(mod, cls_name)
        monkeypatch.setattr(cls, method_name, _boom)

        with pytest.raises(RuntimeError, match="injected calculation failure"):
            engine.step(bars[3])

        monkeypatch.undo()

        # Retry the exact same bar and finish the sequence: must match baseline identically.
        rest = [engine.step(b) for b in bars[3:]]
        assert tuple([*first_three, *rest]) == baseline_records
        assert engine.build_summary() == baseline_summary


@pytest.mark.unit
def test_f11_huge_numeric_overflow_leaves_engine_state_uncorrupted() -> None:
    bars = _full_session(date(2026, 7, 1))[:5]
    baseline = FeatureEngine()
    base_records = tuple(baseline.step(b) for b in bars[:3])
    base_summary = baseline.build_summary()

    engine = FeatureEngine()
    assert engine.step(bars[0]) == base_records[0]

    # Overflowing huge price (1e308 + 1e308 -> inf in EMA seed sum / VWAP typical price).
    huge_bar = replace(bars[1], open=1e308, high=1e308, low=1e308, close=1e308, volume=10)
    with pytest.raises(OverflowError):
        engine.step(huge_bar)

    # Normal retry of bar[1] and bar[2] must produce exact baseline state and lineage.
    r1 = engine.step(bars[1])
    r2 = engine.step(bars[2])
    assert (base_records[0], r1, r2) == base_records
    assert engine.build_summary() == base_summary
