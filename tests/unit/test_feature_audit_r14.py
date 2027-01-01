"""TDD regression and adversarial tests for R14 special-session CAS reconciliation."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from fuzzy_journey.data.canonical.models import CanonicalCandle
from fuzzy_journey.data.validation.candles import ExchangeCalendar
from fuzzy_journey.data.validation.schedules import SessionSchedule
from fuzzy_journey.features import (
    FeatureEngine,
    FeatureInputError,
    SessionContext,
    compute_feature_batch,
    compute_features,
)

IST = ZoneInfo("Asia/Kolkata")
DEC_1 = date(2026, 12, 1)
DEC_2 = date(2026, 12, 2)
JUL_5 = date(2026, 7, 5)  # Sunday, pre-CAS (< 2026-08-03)


def _candle(
    dt_ist: datetime,
    *,
    schedule_id: str = "nse_eq_muhurat_custom_v1",
    version: str = "1.0",
    hist_elig: str,
    cas_status: str,
    close: float = 100.5,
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
        bar_start_utc=start_utc.isoformat(),
        bar_end_utc=end_utc.isoformat(),
        exchange_local_date=dt_ist.date().isoformat(),
        exchange_local_time=dt_ist.time().isoformat(),
        original_source_timestamp=dt_ist.isoformat(),
        open=100.0,
        high=max(101.0, close + 0.5),
        low=min(99.0, close - 0.5),
        close=close,
        volume=100,
        open_interest=0,
        session_class="continuous",
        session_classification_version=version,
        session_schedule_id=schedule_id,
        cas_eligible_status=cas_status,
        historical_cas_eligibility_status=hist_elig,
        provider="upstox",
        source_raw_sha256="a" * 64,
        source_record_index=source_record_index,
        ingested_at_utc="2027-01-01T00:00:00+00:00",
        corporate_action_adjustment_status="unconfirmed",
        normalization_version="1.0",
    )


def _custom_schedule(day: date) -> SessionSchedule:
    return SessionSchedule(
        schedule_id="nse_eq_muhurat_custom_v1",
        version="1.0",
        effective_from=day,
        effective_to=day,
        source="Custom special-session test fixture.",
        cas_applicability="special_override",
        continuous_start=time(18, 15),
        continuous_end=time(19, 10),
    )


@pytest.mark.unit
def test_r14_scenario_a_confirmed_context_rejects_not_assessed_across_all_entry_points() -> None:
    ctx = SessionContext(
        calendar=ExchangeCalendar(calendar_complete=True),
        cas_eligible=True,
        cas_eligible_as_of_date=DEC_1,
        historical_cas_eligibility_confirmed=True,
        special_schedules={DEC_1: _custom_schedule(DEC_1)},
    )
    bad = _candle(
        datetime(2026, 12, 1, 18, 15, tzinfo=IST),
        hist_elig="NOT_ASSESSED",
        cas_status="missing",
    )

    with pytest.raises(FeatureInputError, match="historical_cas_eligibility_status"):
        compute_features((bad,), session_context=ctx)
    with pytest.raises(FeatureInputError, match="historical_cas_eligibility_status"):
        compute_feature_batch((bad,), session_context=ctx)
    with pytest.raises(FeatureInputError, match="historical_cas_eligibility_status"):
        FeatureEngine(session_context=ctx).step(bad)


@pytest.mark.unit
def test_r14_scenario_b_unflagged_custom_schedule_rejects_contradictory_and_invalid_status() -> (
    None
):
    ctx_b1 = SessionContext(special_schedules={DEC_1: _custom_schedule(DEC_1)})
    ctx_b2 = SessionContext(
        calendar=ExchangeCalendar(special_sessions={DEC_1: (time(18, 15), time(19, 10))})
    )

    cases = (
        ("CONFIRMED_ELIGIBLE", "missing", "cas_eligible_status"),
        ("CONFIRMED_NOT_ELIGIBLE", "eligible", "cas_eligible_status"),
        ("NOT_APPLICABLE", "not_eligible", "historical_cas_eligibility_status"),
        ("BOGUS_STATUS", "eligible", "historical_cas_eligibility_status"),
    )
    for hist_elig, cas_status, pattern in cases:
        c_b1 = _candle(
            datetime(2026, 12, 1, 18, 15, tzinfo=IST),
            schedule_id="nse_eq_muhurat_custom_v1",
            version="1.0",
            hist_elig=hist_elig,
            cas_status=cas_status,
        )
        c_b2 = _candle(
            datetime(2026, 12, 1, 18, 15, tzinfo=IST),
            schedule_id="special_session_override_v2",
            version="2.0",
            hist_elig=hist_elig,
            cas_status=cas_status,
        )
        with pytest.raises(FeatureInputError, match=pattern):
            compute_features((c_b1,), session_context=ctx_b1)
        with pytest.raises(FeatureInputError, match=pattern):
            compute_features((c_b2,), session_context=ctx_b2)


@pytest.mark.unit
def test_r14_scenario_c_valid_custom_schedule_and_metadata_checks_still_work() -> None:
    ctx_confirmed = SessionContext(
        calendar=ExchangeCalendar(calendar_complete=True),
        cas_eligible=True,
        cas_eligible_as_of_date=DEC_1,
        historical_cas_eligibility_confirmed=True,
        special_schedules={DEC_1: _custom_schedule(DEC_1)},
    )
    valid = _candle(
        datetime(2026, 12, 1, 18, 15, tzinfo=IST),
        hist_elig="CONFIRMED_ELIGIBLE",
        cas_status="eligible",
    )
    recs = compute_features((valid,), session_context=ctx_confirmed)
    assert len(recs) == 1
    assert recs[0].session_schedule_id == "nse_eq_muhurat_custom_v1"
    assert recs[0].historical_cas_eligibility_status == "CONFIRMED_ELIGIBLE"

    # Version, schedule ID, window, and 5m grid checks remain enforced.
    wrong_ver = _candle(
        datetime(2026, 12, 1, 18, 15, tzinfo=IST),
        version="2.0",
        hist_elig="CONFIRMED_ELIGIBLE",
        cas_status="eligible",
    )
    wrong_id = _candle(
        datetime(2026, 12, 1, 18, 15, tzinfo=IST),
        schedule_id="other_custom_v1",
        hist_elig="CONFIRMED_ELIGIBLE",
        cas_status="eligible",
    )
    out_of_window = _candle(
        datetime(2026, 12, 1, 19, 15, tzinfo=IST),
        hist_elig="CONFIRMED_ELIGIBLE",
        cas_status="eligible",
    )
    off_grid = _candle(
        datetime(2026, 12, 1, 18, 17, tzinfo=IST),
        hist_elig="CONFIRMED_ELIGIBLE",
        cas_status="eligible",
    )
    for bad, pattern in (
        (wrong_ver, "version"),
        (wrong_id, "session_schedule_id"),
        (out_of_window, "outside continuous window"),
        (off_grid, "not aligned"),
    ):
        with pytest.raises(FeatureInputError, match=pattern):
            compute_features((bad,), session_context=ctx_confirmed)


@pytest.mark.unit
def test_r14_scenario_d_pre_cas_special_session_requires_not_applicable_on_both_branches() -> None:
    ctx_b1 = SessionContext(special_schedules={JUL_5: _custom_schedule(JUL_5)})
    ctx_b2 = SessionContext(
        calendar=ExchangeCalendar(special_sessions={JUL_5: (time(18, 15), time(19, 10))})
    )

    ok_b1 = _candle(
        datetime(2026, 7, 5, 18, 15, tzinfo=IST),
        schedule_id="nse_eq_muhurat_custom_v1",
        version="1.0",
        hist_elig="NOT_APPLICABLE",
        cas_status="not_eligible",
    )
    ok_b2 = _candle(
        datetime(2026, 7, 5, 18, 15, tzinfo=IST),
        schedule_id="special_session_override_v2",
        version="2.0",
        hist_elig="NOT_APPLICABLE",
        cas_status="not_eligible",
    )
    assert len(compute_features((ok_b1,), session_context=ctx_b1)) == 1
    assert len(compute_features((ok_b2,), session_context=ctx_b2)) == 1

    # R14-H1: Pre-CAS dates cannot claim CONFIRMED_ELIGIBLE or NOT_ASSESSED even unflagged.
    for bad_hist, bad_cas in (
        ("CONFIRMED_ELIGIBLE", "eligible"),
        ("CONFIRMED_NOT_ELIGIBLE", "not_eligible"),
        ("NOT_ASSESSED", "missing"),
    ):
        bad_b1 = _candle(
            datetime(2026, 7, 5, 18, 15, tzinfo=IST),
            schedule_id="nse_eq_muhurat_custom_v1",
            version="1.0",
            hist_elig=bad_hist,
            cas_status=bad_cas,
        )
        bad_b2 = _candle(
            datetime(2026, 7, 5, 18, 15, tzinfo=IST),
            schedule_id="special_session_override_v2",
            version="2.0",
            hist_elig=bad_hist,
            cas_status=bad_cas,
        )
        with pytest.raises(FeatureInputError, match="NOT_APPLICABLE"):
            compute_features((bad_b1,), session_context=ctx_b1)
        with pytest.raises(FeatureInputError, match="NOT_APPLICABLE"):
            compute_features((bad_b2,), session_context=ctx_b2)


@pytest.mark.unit
def test_r14_scenario_e_branch_parity_for_incomplete_and_same_day_cas_context() -> None:
    ambiguous_cases = (
        # Wrong snapshot date without historical confirmation -> NOT_ASSESSED.
        (True, DEC_2, False, "NOT_ASSESSED", "eligible", "CONFIRMED_ELIGIBLE", "eligible"),
        # Missing snapshot date without historical confirmation -> NOT_ASSESSED.
        (True, None, False, "NOT_ASSESSED", "missing", "CONFIRMED_ELIGIBLE", "eligible"),
        # Missing cas_eligible boolean even with confirmed=True -> NOT_ASSESSED.
        (None, DEC_1, True, "NOT_ASSESSED", "missing", "CONFIRMED_ELIGIBLE", "eligible"),
        # Same-day boolean snapshot (confirmed=False) -> CONFIRMED_NOT_ELIGIBLE (R14-H4).
        (False, DEC_1, False, "CONFIRMED_NOT_ELIGIBLE", "not_eligible", "NOT_ASSESSED", "missing"),
    )
    for cas_elig, as_of, confirmed, ok_hist, ok_cas, bad_hist, bad_cas in ambiguous_cases:
        ctx_b1 = SessionContext(
            cas_eligible=cas_elig,
            cas_eligible_as_of_date=as_of,
            historical_cas_eligibility_confirmed=confirmed,
            special_schedules={DEC_1: _custom_schedule(DEC_1)},
        )
        ctx_b2 = SessionContext(
            calendar=ExchangeCalendar(special_sessions={DEC_1: (time(18, 15), time(19, 10))}),
            cas_eligible=cas_elig,
            cas_eligible_as_of_date=as_of,
            historical_cas_eligibility_confirmed=confirmed,
        )
        for ctx, sid, ver in (
            (ctx_b1, "nse_eq_muhurat_custom_v1", "1.0"),
            (ctx_b2, "special_session_override_v2", "2.0"),
        ):
            good = _candle(
                datetime(2026, 12, 1, 18, 15, tzinfo=IST),
                schedule_id=sid,
                version=ver,
                hist_elig=ok_hist,
                cas_status=ok_cas,
            )
            bad = _candle(
                datetime(2026, 12, 1, 18, 15, tzinfo=IST),
                schedule_id=sid,
                version=ver,
                hist_elig=bad_hist,
                cas_status=bad_cas,
            )
            assert len(compute_features((good,), session_context=ctx)) == 1
            with pytest.raises(FeatureInputError, match="historical_cas_eligibility_status"):
                compute_features((bad,), session_context=ctx)


@pytest.mark.unit
def test_r14_dual_identical_special_session_entries_still_enforce_cas_eligibility() -> None:
    ctx_dual = SessionContext(
        calendar=ExchangeCalendar(special_sessions={DEC_1: (time(18, 15), time(19, 10))}),
        cas_eligible=True,
        cas_eligible_as_of_date=DEC_1,
        historical_cas_eligibility_confirmed=True,
        special_schedules={DEC_1: _custom_schedule(DEC_1)},
    )
    bad = _candle(
        datetime(2026, 12, 1, 18, 15, tzinfo=IST),
        hist_elig="NOT_ASSESSED",
        cas_status="missing",
    )
    ok = _candle(
        datetime(2026, 12, 1, 18, 15, tzinfo=IST),
        hist_elig="CONFIRMED_ELIGIBLE",
        cas_status="eligible",
    )
    with pytest.raises(FeatureInputError, match="historical_cas_eligibility_status"):
        compute_features((bad,), session_context=ctx_dual)
    assert len(compute_features((ok,), session_context=ctx_dual)) == 1


@pytest.mark.unit
def test_r14_engine_step_atomicity_after_rejected_custom_schedule_candle() -> None:
    ctx = SessionContext(
        calendar=ExchangeCalendar(
            known_trading_dates=frozenset({DEC_1}),
            special_sessions={DEC_1: (time(18, 15), time(19, 10))},
        ),
        cas_eligible=True,
        cas_eligible_as_of_date=DEC_1,
        historical_cas_eligibility_confirmed=True,
        special_schedules={DEC_1: _custom_schedule(DEC_1)},
    )
    bar0 = _candle(
        datetime(2026, 12, 1, 18, 15, tzinfo=IST),
        hist_elig="CONFIRMED_ELIGIBLE",
        cas_status="eligible",
        close=100.5,
        source_record_index=0,
    )
    rejected = _candle(
        datetime(2026, 12, 1, 18, 20, tzinfo=IST),
        hist_elig="NOT_ASSESSED",
        cas_status="missing",
        close=250.0,
        source_record_index=1,
    )
    bar1 = _candle(
        datetime(2026, 12, 1, 18, 20, tzinfo=IST),
        hist_elig="CONFIRMED_ELIGIBLE",
        cas_status="eligible",
        close=101.0,
        source_record_index=1,
    )

    baseline = FeatureEngine(session_context=ctx)
    b0 = baseline.step(bar0)
    b1 = baseline.step(bar1)
    b_summary = baseline.build_summary()

    engine = FeatureEngine(session_context=ctx)
    r0 = engine.step(bar0)
    with pytest.raises(FeatureInputError, match="historical_cas_eligibility_status"):
        engine.step(rejected)
    r1 = engine.step(bar1)
    r_summary = engine.build_summary()

    assert (r0, r1) == (b0, b1)
    assert r1.series_input_digest == b1.series_input_digest
    assert r1.series_bar_count == b1.series_bar_count == 2
    assert r1.vwap_session_bar_count == b1.vwap_session_bar_count == 2
    assert r1.session_vwap_proxy == b1.session_vwap_proxy
    assert r1.ema_by_period == b1.ema_by_period
    assert r_summary == b_summary
