"""Regression and adversarial tests for R11, R12, R13, and related audit hypotheses."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from types import MappingProxyType
from zoneinfo import ZoneInfo

import pytest

from fuzzy_journey.data.canonical.models import CanonicalCandle
from fuzzy_journey.data.validation.candles import ExchangeCalendar
from fuzzy_journey.data.validation.schedules import (
    NSE_EQ_CAS_FROM_2026_12_07_V1,
    NSE_EQ_CAS_PRE_2026_12_07_V1,
    NSE_EQ_NON_CAS_V1,
    NSE_EQ_PRE_CAS_V2,
    NSE_EQ_UNCONFIRMED_CAS_LEGACY_V2,
    NSE_EQ_UNCONFIRMED_CAS_REVISED_V2,
    SessionSchedule,
)
from fuzzy_journey.features import (
    FeatureBatchResult,
    FeatureConfig,
    FeatureEngine,
    FeatureInputError,
    IntradayGap,
    SessionCompleteness,
    SessionCompletenessReport,
    SessionContext,
    compute_feature_batch,
    compute_features,
)

IST = ZoneInfo("Asia/Kolkata")


def _candle(
    dt_ist: datetime,
    *,
    schedule_id: str = "nse_eq_pre_cas_v2",
    version: str = "2.0",
    hist_elig: str = "NOT_APPLICABLE",
    cas_status: str = "not_eligible",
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
        high=101.0,
        low=99.0,
        close=100.5,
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


# ---------------------------------------------------------------------------
# R11 + H-I, H-J, H-Q: Deep immutability & element/count validation
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_r11_session_completeness_freezes_lists_and_validates_types_and_counts() -> None:
    open_l = ["2026-07-06T09:15:00+05:30"]
    interior_l = ["2026-07-06T09:25:00+05:30"]
    closing_l = ["2026-07-06T15:25:00+05:30"]
    future_l = ["2026-07-06T15:20:00+05:30"]
    quarantined_l = ["2026-07-06T09:30:00+05:30"]

    sc = SessionCompleteness(
        exchange_local_date="2026-07-06",
        schedule_id="nse_eq_pre_cas_v2",
        schedule_version="2.0",
        expected_slot_count=75,
        observed_slot_count=70,
        missing_opening_slots=open_l,  # type: ignore[arg-type]
        missing_interior_slots=interior_l,  # type: ignore[arg-type]
        missing_closing_slots=closing_l,  # type: ignore[arg-type]
        future_pending_slots=future_l,  # type: ignore[arg-type]
        quarantined_or_unclassified_slots=quarantined_l,  # type: ignore[arg-type]
        status="INCOMPLETE",
    )
    for lst in (open_l, interior_l, closing_l, future_l, quarantined_l):
        lst.append("MUTATED")

    for field_name in (
        "missing_opening_slots",
        "missing_interior_slots",
        "missing_closing_slots",
        "future_pending_slots",
        "quarantined_or_unclassified_slots",
    ):
        value = getattr(sc, field_name)
        assert isinstance(value, tuple)
        assert "MUTATED" not in value

    # replace() must also copy caller-owned lists into independent tuples.
    new_open = ["2026-07-06T09:20:00+05:30"]
    sc2 = replace(sc, missing_opening_slots=new_open)  # type: ignore[arg-type]
    new_open.append("MUTATED_AFTER_REPLACE")
    assert sc2.missing_opening_slots == ("2026-07-06T09:20:00+05:30",)

    # Bare strings, bytes, dicts, and non-str elements must be rejected.
    for bad_slots in ("2026-07-06T09:15:00+05:30", b"09:15", {"a": "b"}, [123], {("x",)}):
        with pytest.raises(TypeError):
            replace(sc, missing_opening_slots=bad_slots)  # type: ignore[arg-type]

    # H-I: negative and bool counts rejected.
    with pytest.raises(ValueError, match="expected_slot_count"):
        replace(sc, expected_slot_count=-1)
    with pytest.raises(ValueError, match="expected_slot_count"):
        replace(sc, expected_slot_count=True)
    with pytest.raises(ValueError, match="observed_slot_count"):
        replace(sc, observed_slot_count=-1)
    with pytest.raises(ValueError, match="observed_slot_count"):
        replace(sc, observed_slot_count=False)


@pytest.mark.unit
def test_r11_session_completeness_report_freezes_and_validates_elements() -> None:
    sc = SessionCompleteness(
        "2026-07-06", "nse_eq_pre_cas_v2", "2.0", 75, 75, (), (), (), (), (), "COMPLETE"
    )
    missing_dates = ["2026-07-07"]
    sessions = [sc]
    report = SessionCompletenessReport(
        status="MISSING_SESSIONS",
        calendar_validation_status="VALIDATED",
        completeness_boundary_mode="DECLARED_HISTORICAL_COMPLETE",
        expected_from_date="2026-07-06",
        expected_to_date="2026-07-07",
        session_complete_as_of_utc=None,
        missing_trading_dates=missing_dates,  # type: ignore[arg-type]
        sessions=sessions,  # type: ignore[arg-type]
    )
    missing_dates.append("2026-07-08")
    sessions.append(sc)

    assert report.missing_trading_dates == ("2026-07-07",)
    assert isinstance(report.sessions, tuple)
    assert len(report.sessions) == 1

    # replace() must also freeze caller lists.
    rep_dates = ["2026-07-09"]
    report2 = replace(report, missing_trading_dates=rep_dates)  # type: ignore[arg-type]
    rep_dates.append("2026-07-10")
    assert report2.missing_trading_dates == ("2026-07-09",)

    # H-J: bare strings and wrong element types rejected.
    with pytest.raises(TypeError, match="missing_trading_dates"):
        replace(report, missing_trading_dates="2026-07-07")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="missing_trading_dates"):
        replace(report, missing_trading_dates=(123,))  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="sessions"):
        replace(report, sessions=("not_a_session",))  # type: ignore[arg-type]


@pytest.mark.unit
def test_r11_summary_record_and_batch_result_deep_immutability_and_serialization() -> None:
    batch = compute_feature_batch(
        (_candle(datetime(2026, 7, 6, 9, 15, tzinfo=IST)),),
        config=FeatureConfig(),
    )
    rec = batch.records[0]
    summary = batch.summary
    gap = IntradayGap("2026-07-06", "2026-07-06T03:50:00+00:00", "2026-07-06T03:55:00+00:00", 5, 1)

    # FeatureBatchSummary.intraday_gaps and warnings freeze caller lists.
    gaps_l = [gap]
    warns_l = ["WARN_A"]
    s2 = replace(
        summary,
        intraday_gap_count=1,
        intraday_gaps=gaps_l,  # type: ignore[arg-type]
        warnings=warns_l,  # type: ignore[arg-type]
    )
    gaps_l.append(gap)
    warns_l.append("WARN_B")
    assert isinstance(s2.intraday_gaps, tuple)
    assert len(s2.intraday_gaps) == s2.intraday_gap_count == 1
    assert s2.warnings == ("WARN_A",)

    # H-Q: bare string with len==1 cannot satisfy intraday_gap_count==1; bad elements fail.
    with pytest.raises(TypeError, match="intraday_gaps"):
        replace(summary, intraday_gap_count=1, intraday_gaps="x")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="intraday_gaps"):
        replace(summary, intraday_gap_count=1, intraday_gaps=["not_a_gap"])  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="warnings"):
        replace(summary, warnings="WARN")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="warnings"):
        replace(summary, warnings=[123])  # type: ignore[arg-type]

    # FeatureRecord.input_quality_flags and warnings freeze lists and reject bare strings.
    flags_l = ["ZERO_VOLUME"]
    rwarns_l = ["NOTE"]
    rec2 = replace(
        rec,
        input_quality_flags=flags_l,  # type: ignore[arg-type]
        warnings=rwarns_l,  # type: ignore[arg-type]
    )
    flags_l.append("MUTATED")
    rwarns_l.append("MUTATED")
    assert rec2.input_quality_flags == ("ZERO_VOLUME",)
    assert rec2.warnings == ("NOTE",)
    with pytest.raises(TypeError, match="warnings"):
        replace(rec, warnings="WARN")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="input_quality_flags"):
        replace(rec, input_quality_flags="ZERO_VOLUME")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="input_quality_flags"):
        replace(rec, input_quality_flags=(99,))  # type: ignore[arg-type]

    # FeatureBatchResult.records freezes lists and validates element & summary types.
    recs_l = [rec]
    br = FeatureBatchResult(records=recs_l, summary=summary)  # type: ignore[arg-type]
    recs_l.append(rec)
    assert isinstance(br.records, tuple)
    assert len(br.records) == 1
    with pytest.raises(TypeError, match="records"):
        FeatureBatchResult(records=["not_a_record"], summary=summary)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="summary"):
        FeatureBatchResult(records=(rec,), summary="not_a_summary")  # type: ignore[arg-type]

    # Serialized JSON-compatible dict must stay detached from frozen dataclasses.
    d = s2.to_dict()
    assert isinstance(d["intraday_gaps"], list)
    assert isinstance(d["warnings"], list)
    d["warnings"].append("EXTERNAL_MUTATION")
    d["intraday_gaps"].append({})
    assert s2.warnings == ("WARN_A",)
    assert len(s2.intraday_gaps) == 1


# ---------------------------------------------------------------------------
# R12 + H-E, H-F, H-V: Reserved built-in schedule IDs & special-session checks
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "reserved_id",
    [
        NSE_EQ_PRE_CAS_V2.schedule_id,
        NSE_EQ_NON_CAS_V1.schedule_id,
        NSE_EQ_CAS_PRE_2026_12_07_V1.schedule_id,
        NSE_EQ_CAS_FROM_2026_12_07_V1.schedule_id,
        NSE_EQ_UNCONFIRMED_CAS_LEGACY_V2.schedule_id,
        NSE_EQ_UNCONFIRMED_CAS_REVISED_V2.schedule_id,
        "special_session_override_v2",
        "nse_eq_non_cas_v2 ",
    ],
)
def test_r12_special_schedules_reject_all_reserved_builtin_ids(reserved_id: str) -> None:
    dec1 = date(2026, 12, 1)
    sched = SessionSchedule(
        schedule_id=reserved_id,
        version="2.0",
        effective_from=dec1,
        effective_to=dec1,
        source="spoof",
        cas_applicability="special_override",
        continuous_start=time(9, 15),
        continuous_end=time(15, 25),
    )
    with pytest.raises(ValueError, match=r"reserved|whitespace"):
        SessionContext(special_schedules={dec1: sched})


@pytest.mark.unit
def test_r12_defensive_runtime_rejection_and_legitimate_custom_special_schedules() -> None:
    dec1 = date(2026, 12, 1)
    dec7 = date(2026, 12, 7)
    sun = date(2026, 7, 5)

    # Whitespace-padded version rejected (H-V).
    with pytest.raises(ValueError, match="whitespace"):
        SessionContext(
            special_schedules={
                dec1: SessionSchedule(
                    "custom_ok_v1",
                    " 1.0",
                    dec1,
                    dec1,
                    "test",
                    "special_override",
                    time(18, 15),
                    time(19, 10),
                )
            }
        )

    # Even if SessionContext.__post_init__ is bypassed via object.__setattr__,
    # validate_grid_and_session still refuses reserved IDs.
    spoof_ctx = SessionContext(calendar=ExchangeCalendar(calendar_complete=True))
    object.__setattr__(
        spoof_ctx,
        "special_schedules",
        MappingProxyType(
            {
                dec7: SessionSchedule(
                    "nse_eq_cas_from_2026_12_07_v2",
                    "2.0",
                    dec7,
                    dec7,
                    "spoof",
                    "cas_eligible",
                    time(9, 15),
                    time(15, 25),
                )
            }
        ),
    )
    bad_candle = _candle(
        datetime(2026, 12, 7, 15, 25, tzinfo=IST),
        schedule_id="nse_eq_cas_from_2026_12_07_v2",
        version="2.0",
        hist_elig="NOT_ASSESSED",
        cas_status="missing",
    )
    with pytest.raises(FeatureInputError, match="reserved"):
        compute_features((bad_candle,), session_context=spoof_ctx)

    # H-F: conflicting dual special-session bounds rejected; identical bounds allowed.
    custom = SessionSchedule(
        "nse_eq_muhurat_custom_v1",
        "1.0",
        sun,
        sun,
        "Fixture",
        "special_override",
        time(18, 15),
        time(19, 10),
    )
    with pytest.raises(ValueError, match="conflicts with"):
        SessionContext(
            calendar=ExchangeCalendar(special_sessions={sun: (time(10, 0), time(11, 0))}),
            special_schedules={sun: custom},
        )
    same_ctx = SessionContext(
        calendar=ExchangeCalendar(special_sessions={sun: (time(18, 15), time(19, 10))}),
        special_schedules={sun: custom},
    )
    ok_custom = _candle(
        datetime(2026, 7, 5, 18, 15, tzinfo=IST),
        schedule_id="nse_eq_muhurat_custom_v1",
        version="1.0",
        hist_elig="NOT_APPLICABLE",
        cas_status="not_eligible",
    )
    assert len(compute_features((ok_custom,), session_context=same_ctx)) == 1

    # H-E: Branch 2 (ExchangeCalendar.special_sessions) enforces CAS eligibility when
    # SessionContext supplies CAS flags.
    b2_ctx = SessionContext(
        calendar=ExchangeCalendar(special_sessions={dec1: (time(18, 15), time(19, 10))}),
        cas_eligible=True,
        cas_eligible_as_of_date=dec1,
        historical_cas_eligibility_confirmed=True,
    )
    b2_mismatch = _candle(
        datetime(2026, 12, 1, 18, 15, tzinfo=IST),
        schedule_id="special_session_override_v2",
        version="2.0",
        hist_elig="NOT_ASSESSED",
        cas_status="missing",
    )
    with pytest.raises(FeatureInputError, match="historical_cas_eligibility_status"):
        compute_features((b2_mismatch,), session_context=b2_ctx)

    b2_bad_cas_status = _candle(
        datetime(2026, 12, 1, 18, 15, tzinfo=IST),
        schedule_id="special_session_override_v2",
        version="2.0",
        hist_elig="CONFIRMED_ELIGIBLE",
        cas_status="missing",
    )
    with pytest.raises(FeatureInputError, match="cas_eligible_status"):
        compute_features((b2_bad_cas_status,), session_context=b2_ctx)

    b2_ok = _candle(
        datetime(2026, 12, 1, 18, 15, tzinfo=IST),
        schedule_id="special_session_override_v2",
        version="2.0",
        hist_elig="CONFIRMED_ELIGIBLE",
        cas_status="eligible",
    )
    assert len(compute_features((b2_ok,), session_context=b2_ctx)) == 1

    # Adv8b: Even when SessionContext omits CAS flags, an internally contradictory
    # CONFIRMED_ELIGIBLE + cas_eligible_status='missing' candle on Branch 2 is rejected.
    b2_unflagged = SessionContext(
        calendar=ExchangeCalendar(special_sessions={dec1: (time(18, 15), time(19, 10))})
    )
    with pytest.raises(FeatureInputError, match="cas_eligible_status"):
        compute_features((b2_bad_cas_status,), session_context=b2_unflagged)
    assert len(compute_features((b2_ok,), session_context=b2_unflagged)) == 1


# ---------------------------------------------------------------------------
# R13 + H-A, H-B, H-C, H-D, H-G: Strict calendar & flag trust boundaries
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "bad_bool",
    ["false", "true", 1, 0, None, [0], object()],
)
def test_r13_calendar_complete_and_hist_confirmed_require_actual_bool(bad_bool: object) -> None:
    with pytest.raises(TypeError, match="calendar_complete must be an actual bool"):
        SessionContext(calendar=ExchangeCalendar(calendar_complete=bad_bool))  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="historical_cas_eligibility_confirmed must be a bool"):
        SessionContext(historical_cas_eligibility_confirmed=bad_bool)  # type: ignore[arg-type]


@pytest.mark.unit
def test_r13_calendar_sets_quarantine_and_date_fields_reject_malformed_inputs() -> None:
    mon = date(2026, 7, 6)
    # Valid authoritative and non-authoritative calendars still behave as expected.
    assert (
        SessionContext(calendar=ExchangeCalendar(calendar_complete=True)).calendar_validation_status
        == "VALIDATED"
    )
    assert (
        SessionContext(
            calendar=ExchangeCalendar(calendar_complete=False)
        ).calendar_validation_status
        == "NOT_ASSESSED"
    )
    assert (
        SessionContext(
            calendar=ExchangeCalendar(known_trading_dates=frozenset({mon}))
        ).calendar_validation_status
        == "VALIDATED"
    )

    # H-B: string or non-date items in known_trading_dates cannot promote authority.
    for bad_dates in (
        "2026-07-06",
        b"2026-07-06",
        {"2026-07-06": True},
        ["2026-07-06"],
        [datetime(2026, 7, 6, 9, 15)],
    ):
        with pytest.raises(TypeError, match="known_trading_dates"):
            SessionContext(
                calendar=ExchangeCalendar(known_trading_dates=bad_dates)  # type: ignore[arg-type]
            )

    # H-C: string or datetime items in holidays rejected.
    for bad_holidays in (
        "2026-07-06",
        ["2026-07-06"],
        [datetime(2026, 7, 6, 9, 15)],
    ):
        with pytest.raises(TypeError, match="holidays"):
            SessionContext(
                calendar=ExchangeCalendar(holidays=bad_holidays)  # type: ignore[arg-type]
            )

    # Non-mapping special_sessions rejected.
    with pytest.raises(TypeError, match="special_sessions"):
        SessionContext(calendar=ExchangeCalendar(special_sessions=[("bad",)]))  # type: ignore[arg-type]

    # H-D: bare string or non-str element in quarantined_slots_by_date rejected.
    with pytest.raises(TypeError, match="quarantined_slots_by_date"):
        SessionContext(quarantined_slots_by_date={mon: "2026-07-06T09:15:00+05:30"})  # type: ignore[dict-item]
    with pytest.raises(TypeError, match="quarantined_slots_by_date"):
        SessionContext(quarantined_slots_by_date={mon: [123]})  # type: ignore[dict-item]
    q_list = ["2026-07-06T09:20:00+05:30", "2026-07-06T09:15:00+05:30"]
    q_ctx = SessionContext(quarantined_slots_by_date={mon: q_list})  # type: ignore[dict-item]
    q_list.append("MUTATED")
    assert q_ctx.quarantined_slots_by_date[mon] == (
        "2026-07-06T09:15:00+05:30",
        "2026-07-06T09:20:00+05:30",
    )

    # H-G: datetime rejected on date-only SessionContext fields.
    dt = datetime(2026, 7, 6, 9, 15)
    with pytest.raises(TypeError, match="expected_from_date"):
        SessionContext(expected_from_date=dt)
    with pytest.raises(TypeError, match="expected_to_date"):
        SessionContext(expected_to_date=dt)
    with pytest.raises(TypeError, match="cas_eligible_as_of_date"):
        SessionContext(cas_eligible_as_of_date=dt)


@pytest.mark.unit
def test_r11_r12_r13_engine_step_atomicity_preserved_after_validation_failure() -> None:
    dec1 = date(2026, 12, 1)
    ctx = SessionContext(
        calendar=ExchangeCalendar(
            known_trading_dates=frozenset({dec1}),
            special_sessions={dec1: (time(18, 15), time(19, 10))},
        ),
        cas_eligible=True,
        cas_eligible_as_of_date=dec1,
        historical_cas_eligibility_confirmed=True,
    )
    bar0 = _candle(
        datetime(2026, 12, 1, 18, 15, tzinfo=IST),
        schedule_id="special_session_override_v2",
        hist_elig="CONFIRMED_ELIGIBLE",
        cas_status="eligible",
        source_record_index=0,
    )
    bad_bar1 = _candle(
        datetime(2026, 12, 1, 18, 20, tzinfo=IST),
        schedule_id="special_session_override_v2",
        hist_elig="NOT_ASSESSED",
        cas_status="missing",
        source_record_index=1,
    )
    ok_bar1 = _candle(
        datetime(2026, 12, 1, 18, 20, tzinfo=IST),
        schedule_id="special_session_override_v2",
        hist_elig="CONFIRMED_ELIGIBLE",
        cas_status="eligible",
        source_record_index=1,
    )

    baseline = FeatureEngine(session_context=ctx)
    b0 = baseline.step(bar0)
    b1 = baseline.step(ok_bar1)

    engine = FeatureEngine(session_context=ctx)
    r0 = engine.step(bar0)
    with pytest.raises(FeatureInputError, match="historical_cas_eligibility_status"):
        engine.step(bad_bar1)
    r1 = engine.step(ok_bar1)

    assert (r0, r1) == (b0, b1)
    assert engine.build_summary() == baseline.build_summary()
