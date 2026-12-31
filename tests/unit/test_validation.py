"""Unit tests for Phase 1 OHLCV validation, CAS Option A v2 schedules, and coverage."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from fuzzy_journey.data.models import CandleRecord
from fuzzy_journey.data.validation import (
    NSE_EQ_CAS_FROM_2026_12_07_V1,
    NSE_EQ_CAS_PRE_2026_12_07_V1,
    NSE_EQ_NON_CAS_V1,
    NSE_EQ_PRE_CAS_V2,
    NSE_EQ_UNCONFIRMED_CAS_LEGACY_V2,
    NSE_EQ_UNCONFIRMED_CAS_REVISED_V2,
    SESSION_CLASS_CLOSING_AUCTION,
    SESSION_CLASS_CONTINUOUS,
    SESSION_CLASS_UNCLASSIFIED_EXTENDED,
    SESSION_CLASSIFICATION_VERSION,
    ExchangeCalendar,
    resolve_session_schedule,
    validate_candles,
)

IST = ZoneInfo("Asia/Kolkata")


def _session(
    trading_date: date,
    *,
    start: time = time(9, 15),
    end: time = time(15, 25),
    skip_times: set[time] | None = None,
    volume: int = 1000,
) -> list[CandleRecord]:
    skip = skip_times or set()
    rows: list[CandleRecord] = []
    current = datetime.combine(trading_date, start, tzinfo=IST)
    stop = datetime.combine(trading_date, end, tzinfo=IST)
    while current <= stop:
        if current.timetz().replace(tzinfo=None) not in skip:
            rows.append(
                CandleRecord(
                    timestamp=current,
                    open=100.0,
                    high=101.0,
                    low=99.0,
                    close=100.5,
                    volume=volume,
                )
            )
        current += timedelta(minutes=5)
    return rows


@pytest.mark.unit
def test_empty_candles_rejected_as_no_data() -> None:
    report = validate_candles([], from_date=date(2026, 12, 1), to_date=date(2026, 12, 2))

    assert report.is_valid is False
    assert report.total_records == 0
    assert report.accepted_records == 0
    assert report.rejected_records == 0
    assert report.coverage_status == "NO_DATA"
    assert report.session_classification_version == SESSION_CLASSIFICATION_VERSION
    assert report.historical_cas_eligibility_status == "NOT_ASSESSED"
    assert any(issue.code == "NO_DATA" and issue.severity == "error" for issue in report.issues)


@pytest.mark.unit
def test_valid_full_nse_sessions_with_authoritative_calendar_pass() -> None:
    # 2026-12-01 (Tue) and 2026-12-02 (Wed), confirmed non-CAS, 75 bars each.
    candles = _session(date(2026, 12, 1)) + _session(date(2026, 12, 2))
    cal = ExchangeCalendar(calendar_complete=True)
    report = validate_candles(
        candles,
        from_date=date(2026, 12, 1),
        to_date=date(2026, 12, 2),
        calendar=cal,
        cas_eligible=False,
        historical_cas_eligibility_confirmed=True,
    )

    assert report.is_valid is True
    assert report.coverage_status == "COMPLETE"
    assert report.historical_cas_eligibility_status == "CONFIRMED_NOT_ELIGIBLE"
    assert report.total_records == 150
    assert report.accepted_records == 150
    assert report.rejected_records == 0
    assert report.continuous_session.total_records == 150
    assert report.continuous_session.coverage_status == "COMPLETE"
    assert report.closing_auction_session.total_records == 0
    assert report.closing_auction_session.coverage_status == "NOT_APPLICABLE"
    assert report.unclassified_extended_session.total_records == 0
    assert report.missing_trading_dates == ()
    assert report.expected_missing_intervals == ()
    assert report.closing_auction_missing_intervals == ()
    assert report.issues == ()


@pytest.mark.unit
def test_whole_missing_trading_day_detected_and_unverified_calendar_honest() -> None:
    # Mon 2026-12-07 complete, Tue 2026-12-08 MISSING, Wed 2026-12-09 complete.
    candles = _session(date(2026, 12, 7)) + _session(date(2026, 12, 9))

    unverified = validate_candles(
        candles,
        from_date=date(2026, 12, 7),
        to_date=date(2026, 12, 9),
        cas_eligible=False,
        historical_cas_eligibility_confirmed=True,
    )
    assert unverified.coverage_status == "NOT_ASSESSED"
    assert unverified.missing_trading_dates == ("2026-12-08",)
    assert any(issue.code == "MISSING_OR_UNVERIFIED_TRADING_DAY" for issue in unverified.issues)

    strict = validate_candles(
        candles,
        from_date=date(2026, 12, 7),
        to_date=date(2026, 12, 9),
        calendar=ExchangeCalendar(calendar_complete=True),
        cas_eligible=False,
        historical_cas_eligibility_confirmed=True,
    )
    assert strict.is_valid is False
    assert strict.coverage_status == "INCOMPLETE"
    assert strict.missing_trading_dates == ("2026-12-08",)
    assert any(
        issue.code == "MISSING_TRADING_DAY" and issue.severity == "error" for issue in strict.issues
    )


@pytest.mark.unit
def test_weekends_holidays_and_special_sessions_handled_honestly() -> None:
    candles = _session(date(2026, 12, 4)) + _session(date(2026, 12, 8))
    cal = ExchangeCalendar(holidays=frozenset({date(2026, 12, 7)}), calendar_complete=True)
    report = validate_candles(
        candles,
        from_date=date(2026, 12, 4),
        to_date=date(2026, 12, 8),
        calendar=cal,
        cas_eligible=False,
        historical_cas_eligibility_confirmed=True,
    )
    assert report.is_valid is True
    assert report.coverage_status == "COMPLETE"
    assert report.missing_trading_dates == ()

    sunday = date(2026, 12, 6)
    special_bars = _session(sunday, start=time(18, 0), end=time(18, 55))
    rejected = validate_candles(special_bars)
    assert rejected.is_valid is False
    assert rejected.accepted_records == 0
    assert rejected.rejected_records == len(special_bars)
    assert rejected.unclassified_extended_session.total_records == len(special_bars)

    accepted = validate_candles(
        special_bars,
        from_date=sunday,
        to_date=sunday,
        calendar=ExchangeCalendar(
            special_sessions={sunday: (time(18, 0), time(18, 55))},
            calendar_complete=True,
        ),
    )
    assert accepted.is_valid is True
    assert accepted.coverage_status == "COMPLETE"
    assert accepted.accepted_records == len(special_bars)
    assert accepted.session_schedule_ids == ("special_session_override_v2",)


@pytest.mark.unit
def test_all_out_of_session_and_mixed_batches_rejected() -> None:
    pre_open = [
        CandleRecord(datetime(2026, 12, 1, 9, 0, tzinfo=IST), 100.0, 101.0, 99.0, 100.5, 10),
        CandleRecord(datetime(2026, 12, 1, 9, 5, tzinfo=IST), 100.0, 101.0, 99.0, 100.5, 10),
    ]
    report_all = validate_candles(pre_open)
    assert report_all.is_valid is False
    assert report_all.accepted_records == 0
    assert report_all.rejected_records == 2
    assert len(report_all.outside_session_timestamps) == 2
    assert report_all.unclassified_extended_session.rejected_records == 2
    assert report_all.unclassified_extended_session.coverage_status == "REJECTED"

    mixed = [
        *pre_open,
        CandleRecord(datetime(2026, 12, 1, 9, 15, tzinfo=IST), 100.0, 101.0, 99.0, 100.5, 10),
    ]
    report_mixed = validate_candles(mixed)
    assert report_mixed.is_valid is False
    assert report_mixed.accepted_records == 1
    assert report_mixed.rejected_records == 2
    assert report_mixed.continuous_session.accepted_records == 1
    assert report_mixed.unclassified_extended_session.rejected_records == 2


@pytest.mark.unit
def test_intraday_missing_interval_reported_without_autofill() -> None:
    candles = _session(date(2026, 12, 1), skip_times={time(10, 0), time(10, 5)})
    report = validate_candles(
        candles,
        from_date=date(2026, 12, 1),
        to_date=date(2026, 12, 1),
        calendar=ExchangeCalendar(calendar_complete=True),
        cas_eligible=False,
        historical_cas_eligibility_confirmed=True,
    )

    assert report.is_valid is True
    assert report.coverage_status == "INCOMPLETE"
    assert report.total_records == 73
    assert report.expected_missing_intervals == (
        "2026-12-01T10:00:00+05:30",
        "2026-12-01T10:05:00+05:30",
    )
    assert any(issue.code == "MISSING_INTRADAY_INTERVALS" for issue in report.issues)


@pytest.mark.unit
def test_ohlc_price_volume_timezone_and_grid_errors_are_reported() -> None:
    candles = [
        CandleRecord(datetime(2026, 12, 1, 9, 15, tzinfo=IST), math.nan, 101.0, 99.0, 100.0, 10),
        CandleRecord(datetime(2026, 12, 1, 9, 20, tzinfo=IST), 100.0, 99.0, 98.0, 99.5, 10),
        CandleRecord(datetime(2026, 12, 1, 9, 25, tzinfo=IST), 100.0, 101.0, 100.5, 100.2, 10),
        CandleRecord(datetime(2026, 12, 1, 9, 30, tzinfo=IST), 100.0, 101.0, 99.0, 100.0, -5),
        CandleRecord(datetime(2026, 12, 1, 9, 32, tzinfo=IST), 100.0, 101.0, 99.0, 100.0, 10),
        CandleRecord(datetime(2026, 12, 1, 9, 35, tzinfo=UTC), 100.0, 101.0, 99.0, 100.0, 10),
        CandleRecord(datetime(2026, 12, 1, 9, 40), 100.0, 101.0, 99.0, 100.0, 10),
    ]
    report = validate_candles(candles)
    codes = {issue.code for issue in report.issues}

    assert report.is_valid is False
    assert report.rejected_records == 7
    assert report.accepted_records == 0
    assert report.continuous_session.ohlc_error_count == 3
    assert report.unclassified_extended_session.total_records == 1
    assert report.unclassified_extended_session.coverage_status == "REJECTED"
    assert "INVALID_PRICE" in codes
    assert "HIGH_BELOW_OPEN_CLOSE" in codes
    assert "LOW_ABOVE_OPEN_CLOSE" in codes
    assert "INVALID_VOLUME" in codes
    assert "OFF_INTERVAL_BOUNDARY" in codes
    assert "UNEXPECTED_TIMEZONE" in codes
    assert "MISSING_TIMEZONE" in codes


@pytest.mark.unit
def test_duplicates_excluded_from_accepted_records_and_order_detected() -> None:
    t1 = datetime(2026, 12, 1, 9, 15, tzinfo=IST)
    t2 = datetime(2026, 12, 1, 9, 20, tzinfo=IST)
    candles = [
        CandleRecord(t2, 100.0, 101.0, 99.0, 100.5, 10),
        CandleRecord(t1, 100.0, 101.0, 99.0, 100.5, 10),
        CandleRecord(t1, 100.0, 101.0, 99.0, 100.5, 10),
    ]
    report = validate_candles(candles)

    assert report.is_valid is False
    assert report.total_records == 3
    assert report.accepted_records == 1
    assert report.rejected_records == 2
    assert report.received_order == "descending"
    assert report.received_chronological is False
    assert report.duplicate_timestamps == ("2026-12-01T09:15:00+05:30",)
    assert report.continuous_session.duplicate_timestamps == ("2026-12-01T09:15:00+05:30",)


@pytest.mark.unit
def test_schedule_resolver_all_effective_boundaries() -> None:
    # Before 2026-08-03: CAS did not exist; always pre-CAS regular session.
    pre_cas = resolve_session_schedule(
        date(2026, 8, 2),
        cas_eligible=True,
        cas_eligible_as_of_date=date(2026, 12, 31),
        historical_cas_eligibility_confirmed=False,
    )
    assert pre_cas.schedule == NSE_EQ_PRE_CAS_V2
    assert pre_cas.schedule.effective_to == date(2026, 8, 2)
    assert pre_cas.eligibility_status == "NOT_APPLICABLE"

    # 2026-08-03 through 2026-12-06 confirmed CAS-eligible -> legacy CAS schedule.
    launch_day = resolve_session_schedule(
        date(2026, 8, 3),
        cas_eligible=True,
        historical_cas_eligibility_confirmed=True,
    )
    legacy_end = resolve_session_schedule(
        date(2026, 12, 6),
        cas_eligible=True,
        historical_cas_eligibility_confirmed=True,
    )
    assert launch_day.schedule == NSE_EQ_CAS_PRE_2026_12_07_V1
    assert launch_day.schedule.effective_from == date(2026, 8, 3)
    assert legacy_end.schedule == NSE_EQ_CAS_PRE_2026_12_07_V1
    assert legacy_end.eligibility_status == "CONFIRMED_ELIGIBLE"

    # 2026-12-07+ confirmed CAS-eligible -> revised CAS schedule.
    revised = resolve_session_schedule(
        date(2026, 12, 7),
        cas_eligible=True,
        historical_cas_eligibility_confirmed=True,
    )
    non_cas = resolve_session_schedule(
        date(2026, 12, 7),
        cas_eligible=False,
        historical_cas_eligibility_confirmed=True,
    )
    assert revised.schedule == NSE_EQ_CAS_FROM_2026_12_07_V1
    assert revised.eligibility_status == "CONFIRMED_ELIGIBLE"
    assert non_cas.schedule == NSE_EQ_NON_CAS_V1
    assert non_cas.eligibility_status == "CONFIRMED_NOT_ELIGIBLE"

    # Unconfirmed snapshots (>= 2026-08-03) NEVER return a definitive CAS/non-CAS schedule.
    for flag in (True, False, None):
        unc_legacy = resolve_session_schedule(
            date(2026, 12, 4),
            cas_eligible=flag,
            cas_eligible_as_of_date=date(2026, 12, 31),
        )
        unc_revised = resolve_session_schedule(
            date(2026, 12, 7),
            cas_eligible=flag,
            cas_eligible_as_of_date=date(2026, 12, 31),
        )
        assert unc_legacy.schedule == NSE_EQ_UNCONFIRMED_CAS_LEGACY_V2
        assert unc_legacy.eligibility_status == "NOT_ASSESSED"
        assert unc_revised.schedule == NSE_EQ_UNCONFIRMED_CAS_REVISED_V2
        assert unc_revised.eligibility_status == "NOT_ASSESSED"


@pytest.mark.unit
def test_pre_august_3_2026_history_uses_full_continuous_session_even_for_cas_stock() -> None:
    friday = date(2026, 7, 31)
    candles = _session(friday, start=time(9, 15), end=time(15, 25))
    report = validate_candles(
        candles,
        from_date=friday,
        to_date=friday,
        calendar=ExchangeCalendar(calendar_complete=True),
        cas_eligible=True,
        cas_eligible_as_of_date=date(2026, 12, 31),
        historical_cas_eligibility_confirmed=False,
    )
    assert report.is_valid is True
    assert report.coverage_status == "COMPLETE"
    assert report.historical_cas_eligibility_status == "NOT_APPLICABLE"
    assert report.session_schedule_ids == ("nse_eq_pre_cas_v2",)
    assert report.continuous_session.total_records == 75
    assert report.continuous_session.coverage_status == "COMPLETE"
    assert report.closing_auction_session.total_records == 0
    assert report.closing_auction_session.coverage_status == "NOT_APPLICABLE"
    assert report.unclassified_extended_session.total_records == 0


@pytest.mark.unit
def test_pre_dec7_cas_separates_1515_1520_1525_from_continuous_and_reports_1530_gap() -> None:
    friday = date(2026, 12, 4)
    candles = [
        *_session(friday, start=time(9, 15), end=time(15, 10)),
        CandleRecord(datetime(2026, 12, 4, 15, 15, tzinfo=IST), 100.0, 100.0, 100.0, 100.0, 0),
        CandleRecord(datetime(2026, 12, 4, 15, 20, tzinfo=IST), 100.0, 100.0, 100.0, 100.0, 0),
        CandleRecord(datetime(2026, 12, 4, 15, 25, tzinfo=IST), 100.0, 102.0, 100.0, 102.0, 50000),
    ]
    report = validate_candles(
        candles,
        from_date=friday,
        to_date=friday,
        calendar=ExchangeCalendar(calendar_complete=True),
        cas_eligible=True,
        historical_cas_eligibility_confirmed=True,
    )

    assert report.is_valid is True
    assert report.session_schedule_ids == ("nse_eq_cas_2026_08_03_to_2026_12_06_v2",)
    assert report.continuous_session.total_records == 72
    assert report.continuous_session.zero_volume_records == 0
    assert report.continuous_session.coverage_status == "COMPLETE"
    assert report.closing_auction_session.total_records == 3
    assert report.closing_auction_session.zero_volume_records == 2
    assert report.closing_auction_missing_intervals == ("2026-12-04T15:30:00+05:30",)
    assert report.closing_auction_session.coverage_status == "INCOMPLETE"
    assert report.coverage_status == "INCOMPLETE"
    assert report.unclassified_extended_session.total_records == 0

    non_cas = validate_candles(
        candles,
        from_date=friday,
        to_date=friday,
        calendar=ExchangeCalendar(calendar_complete=True),
        cas_eligible=False,
        historical_cas_eligibility_confirmed=True,
    )
    assert non_cas.session_schedule_ids == ("nse_eq_non_cas_v2",)
    assert non_cas.continuous_session.total_records == 75
    assert non_cas.closing_auction_session.total_records == 0
    assert non_cas.coverage_status == "COMPLETE"

    extra = [
        *candles,
        CandleRecord(datetime(2026, 12, 4, 15, 30, tzinfo=IST), 102.0, 102.0, 102.0, 102.0, 0),
        CandleRecord(datetime(2026, 12, 4, 15, 35, tzinfo=IST), 102.0, 102.0, 102.0, 102.0, 0),
    ]
    pre_over = validate_candles(
        extra,
        from_date=friday,
        to_date=friday,
        calendar=ExchangeCalendar(calendar_complete=True),
        cas_eligible=True,
        historical_cas_eligibility_confirmed=True,
    )
    assert pre_over.is_valid is False
    assert pre_over.closing_auction_session.total_records == 4
    assert pre_over.unclassified_extended_session.total_records == 1
    assert pre_over.outside_session_timestamps == ("2026-12-04T15:35:00+05:30",)


@pytest.mark.unit
def test_revised_dec7_cas_accepts_1530_1535_only_for_eligible_and_rejects_outside() -> None:
    monday = date(2026, 12, 7)
    base = _session(monday, start=time(9, 15), end=time(15, 25))
    cas_bars = [
        CandleRecord(datetime(2026, 12, 7, 15, 30, tzinfo=IST), 100.5, 100.5, 100.5, 100.5, 0),
        CandleRecord(datetime(2026, 12, 7, 15, 35, tzinfo=IST), 100.5, 102.0, 100.5, 102.0, 12000),
    ]
    outside_bar = CandleRecord(
        datetime(2026, 12, 7, 15, 40, tzinfo=IST), 102.0, 102.0, 102.0, 102.0, 10
    )

    eligible = validate_candles(
        base + cas_bars,
        from_date=monday,
        to_date=monday,
        calendar=ExchangeCalendar(calendar_complete=True),
        cas_eligible=True,
        historical_cas_eligibility_confirmed=True,
    )
    assert eligible.is_valid is True
    assert eligible.coverage_status == "COMPLETE"
    assert eligible.session_schedule_ids == ("nse_eq_cas_from_2026_12_07_v2",)
    assert eligible.continuous_session.total_records == 75
    assert eligible.closing_auction_session.total_records == 2
    assert eligible.closing_auction_session.coverage_status == "COMPLETE"
    assert eligible.unclassified_extended_session.total_records == 0

    with_extra = validate_candles(
        base + cas_bars + [outside_bar],
        from_date=monday,
        to_date=monday,
        calendar=ExchangeCalendar(calendar_complete=True),
        cas_eligible=True,
        historical_cas_eligibility_confirmed=True,
    )
    assert with_extra.is_valid is False
    assert with_extra.unclassified_extended_session.total_records == 1
    assert with_extra.outside_session_timestamps == ("2026-12-07T15:40:00+05:30",)

    non_cas = validate_candles(
        base + cas_bars,
        from_date=monday,
        to_date=monday,
        calendar=ExchangeCalendar(calendar_complete=True),
        cas_eligible=False,
        historical_cas_eligibility_confirmed=True,
    )
    assert non_cas.is_valid is False
    assert non_cas.continuous_session.accepted_records == 75
    assert non_cas.closing_auction_session.total_records == 0
    assert non_cas.unclassified_extended_session.rejected_records == 2
    assert non_cas.outside_session_timestamps == (
        "2026-12-07T15:30:00+05:30",
        "2026-12-07T15:35:00+05:30",
    )

    # Unknown/malformed cas_eligible on Dec 7+: 15:30/15:35 held in unclassified_extended.
    unknown = validate_candles(
        base + cas_bars,
        from_date=monday,
        to_date=monday,
        calendar=ExchangeCalendar(calendar_complete=True),
        cas_eligible=None,
        cas_eligible_status="malformed",
    )
    assert unknown.is_valid is False
    assert unknown.cas_eligible_status == "malformed"
    assert unknown.historical_cas_eligibility_status == "NOT_ASSESSED"
    assert unknown.coverage_status == "NOT_ASSESSED"
    assert unknown.closing_auction_session.total_records == 0
    assert unknown.unclassified_extended_session.total_records == 2
    assert unknown.unclassified_extended_session.coverage_status == "NOT_ASSESSED"
    assert unknown.ambiguous_cas_window_timestamps == (
        "2026-12-07T15:30:00+05:30",
        "2026-12-07T15:35:00+05:30",
    )
    assert unknown.outside_session_timestamps == ()
    assert any(issue.code == "CAS_ELIGIBILITY_UNKNOWN" for issue in unknown.issues)
    assert any(issue.code == "UNCONFIRMED_CAS_WINDOW_NOT_ASSESSED" for issue in unknown.issues)


@pytest.mark.unit
def test_unconfirmed_true_and_false_snapshots_do_not_assert_historical_classes() -> None:
    friday = date(2026, 12, 4)
    monday = date(2026, 12, 7)
    dec4_bars = [
        *_session(friday, start=time(9, 15), end=time(15, 10)),
        CandleRecord(datetime(2026, 12, 4, 15, 15, tzinfo=IST), 100.0, 100.0, 100.0, 100.0, 0),
        CandleRecord(datetime(2026, 12, 4, 15, 20, tzinfo=IST), 100.0, 100.0, 100.0, 100.0, 0),
        CandleRecord(datetime(2026, 12, 4, 15, 25, tzinfo=IST), 100.0, 101.0, 99.0, 100.5, 500),
    ]
    dec7_bars = [
        *_session(monday, start=time(9, 15), end=time(15, 25)),
        CandleRecord(datetime(2026, 12, 7, 15, 30, tzinfo=IST), 100.0, 100.0, 100.0, 100.0, 0),
        CandleRecord(datetime(2026, 12, 7, 15, 35, tzinfo=IST), 100.0, 101.0, 99.0, 100.5, 800),
    ]

    # Future snapshot (2026-12-31) with True OR False must NOT assert classes on Dec 4 or Dec 7.
    for flag in (True, False):
        r4 = validate_candles(
            dec4_bars,
            from_date=friday,
            to_date=friday,
            calendar=ExchangeCalendar(calendar_complete=True),
            cas_eligible=flag,
            cas_eligible_as_of_date=date(2026, 12, 31),
            historical_cas_eligibility_confirmed=False,
        )
        assert r4.is_valid is False
        assert r4.historical_cas_eligibility_status == "NOT_ASSESSED"
        assert r4.coverage_status == "NOT_ASSESSED"
        assert r4.session_schedule_ids == ("nse_eq_unconfirmed_cas_2026_08_03_to_2026_12_06_v2",)
        assert r4.continuous_session.total_records == 72
        assert r4.continuous_session.accepted_records == 72
        assert r4.closing_auction_session.total_records == 0
        assert r4.unclassified_extended_session.total_records == 3
        assert r4.unclassified_extended_session.accepted_records == 0
        assert r4.unclassified_extended_session.rejected_records == 3
        assert r4.unclassified_extended_session.coverage_status == "NOT_ASSESSED"
        assert len(r4.ambiguous_cas_window_timestamps) == 3
        assert r4.outside_session_timestamps == ()

        r7 = validate_candles(
            dec7_bars,
            from_date=monday,
            to_date=monday,
            calendar=ExchangeCalendar(calendar_complete=True),
            cas_eligible=flag,
            cas_eligible_as_of_date=date(2026, 12, 31),
            historical_cas_eligibility_confirmed=False,
        )
        assert r7.is_valid is False
        assert r7.historical_cas_eligibility_status == "NOT_ASSESSED"
        assert r7.session_schedule_ids == ("nse_eq_unconfirmed_cas_from_2026_12_07_v2",)
        assert r7.continuous_session.total_records == 75
        assert r7.closing_auction_session.total_records == 0
        assert r7.unclassified_extended_session.total_records == 2
        assert r7.unclassified_extended_session.coverage_status == "NOT_ASSESSED"
        assert len(r7.ambiguous_cas_window_timestamps) == 2
        assert r7.outside_session_timestamps == ()

    # Same-date BOD snapshot controls DO apply the definitive schedule for that date.
    c4_true = validate_candles(
        dec4_bars,
        from_date=friday,
        to_date=friday,
        calendar=ExchangeCalendar(calendar_complete=True),
        cas_eligible=True,
        cas_eligible_as_of_date=friday,
        historical_cas_eligibility_confirmed=False,
    )
    assert c4_true.historical_cas_eligibility_status == "CONFIRMED_ELIGIBLE"
    assert c4_true.continuous_session.total_records == 72
    assert c4_true.closing_auction_session.total_records == 3

    c4_false = validate_candles(
        dec4_bars,
        from_date=friday,
        to_date=friday,
        calendar=ExchangeCalendar(calendar_complete=True),
        cas_eligible=False,
        cas_eligible_as_of_date=friday,
        historical_cas_eligibility_confirmed=False,
    )
    assert c4_false.historical_cas_eligibility_status == "CONFIRMED_NOT_ELIGIBLE"
    assert c4_false.continuous_session.total_records == 75
    assert c4_false.closing_auction_session.total_records == 0
    assert c4_false.is_valid is True

    c7_true = validate_candles(
        dec7_bars,
        from_date=monday,
        to_date=monday,
        calendar=ExchangeCalendar(calendar_complete=True),
        cas_eligible=True,
        cas_eligible_as_of_date=monday,
        historical_cas_eligibility_confirmed=False,
    )
    assert c7_true.historical_cas_eligibility_status == "CONFIRMED_ELIGIBLE"
    assert c7_true.closing_auction_session.total_records == 2
    assert c7_true.is_valid is True

    c7_false = validate_candles(
        dec7_bars,
        from_date=monday,
        to_date=monday,
        calendar=ExchangeCalendar(calendar_complete=True),
        cas_eligible=False,
        cas_eligible_as_of_date=monday,
        historical_cas_eligibility_confirmed=False,
    )
    assert c7_false.historical_cas_eligibility_status == "CONFIRMED_NOT_ELIGIBLE"
    assert c7_false.outside_session_timestamps == (
        "2026-12-07T15:30:00+05:30",
        "2026-12-07T15:35:00+05:30",
    )
    assert c7_false.is_valid is False


@pytest.mark.unit
def test_invalid_ohlc_and_duplicate_pair_leave_usable_coverage_incomplete() -> None:
    monday = date(2026, 12, 7)
    base = _session(monday, start=time(9, 15), end=time(15, 25))

    # 1. Invalid OHLC row at 10:00 must NOT satisfy the 10:00 usable coverage slot.
    bad_ohlc_day = [
        CandleRecord(c.timestamp, 100.0, 99.0, 98.0, 99.5, 100)
        if c.timestamp.hour == 10 and c.timestamp.minute == 0
        else c
        for c in base
    ]
    r_ohlc = validate_candles(
        bad_ohlc_day,
        from_date=monday,
        to_date=monday,
        calendar=ExchangeCalendar(calendar_complete=True),
        cas_eligible=False,
        historical_cas_eligibility_confirmed=True,
    )
    assert r_ohlc.is_valid is False
    assert r_ohlc.coverage_status == "INCOMPLETE"
    assert r_ohlc.continuous_session.coverage_status == "INCOMPLETE"
    assert r_ohlc.continuous_session.accepted_records == 74
    assert r_ohlc.expected_missing_intervals == ("2026-12-07T10:00:00+05:30",)

    # 2. Duplicate pair at 10:05 (both rejected) must NOT satisfy the 10:05 usable coverage slot.
    dup_bar = next(c for c in base if c.timestamp.hour == 10 and c.timestamp.minute == 5)
    dup_idx = base.index(dup_bar)
    dup_day = [*base[: dup_idx + 1], dup_bar, *base[dup_idx + 1 :]]
    r_dup = validate_candles(
        dup_day,
        from_date=monday,
        to_date=monday,
        calendar=ExchangeCalendar(calendar_complete=True),
        cas_eligible=False,
        historical_cas_eligibility_confirmed=True,
    )
    assert r_dup.is_valid is False
    assert r_dup.coverage_status == "INCOMPLETE"
    assert r_dup.continuous_session.coverage_status == "INCOMPLETE"
    assert r_dup.continuous_session.accepted_records == 74
    assert r_dup.continuous_session.rejected_records == 2
    assert r_dup.expected_missing_intervals == ("2026-12-07T10:05:00+05:30",)

    # 3. Invalid OHLC row in closing_auction must NOT satisfy that CAS slot.
    cas_bad = [
        *base,
        CandleRecord(datetime(2026, 12, 7, 15, 30, tzinfo=IST), 100.0, 100.0, 100.0, 100.0, 0),
        CandleRecord(datetime(2026, 12, 7, 15, 35, tzinfo=IST), 100.0, 99.0, 98.0, 99.5, 500),
    ]
    r_cas = validate_candles(
        cas_bad,
        from_date=monday,
        to_date=monday,
        calendar=ExchangeCalendar(calendar_complete=True),
        cas_eligible=True,
        historical_cas_eligibility_confirmed=True,
    )
    assert r_cas.is_valid is False
    assert r_cas.continuous_session.coverage_status == "COMPLETE"
    assert r_cas.closing_auction_session.coverage_status == "INCOMPLETE"
    assert r_cas.closing_auction_missing_intervals == ("2026-12-07T15:35:00+05:30",)
    assert r_cas.coverage_status == "INCOMPLETE"


@pytest.mark.unit
def test_known_trading_dates_rejects_omitted_weekday_candles() -> None:
    # Wednesday 2026-12-02 is omitted from authoritative known_trading_dates.
    tue = date(2026, 12, 1)
    thu = date(2026, 12, 3)
    candles = [
        *_session(tue, start=time(9, 15), end=time(15, 25)),
        CandleRecord(datetime(2026, 12, 2, 9, 15, tzinfo=IST), 100.0, 101.0, 99.0, 100.5, 100),
    ]
    report = validate_candles(
        candles,
        from_date=tue,
        to_date=thu,
        calendar=ExchangeCalendar(known_trading_dates=frozenset({tue, thu})),
        cas_eligible=False,
        historical_cas_eligibility_confirmed=True,
    )
    assert report.is_valid is False
    assert report.continuous_session.accepted_records == 75
    assert report.unclassified_extended_session.rejected_records == 1
    assert report.outside_session_timestamps == ("2026-12-02T09:15:00+05:30",)
    assert report.missing_trading_dates == ("2026-12-03",)
    assert report.coverage_status == "INCOMPLETE"


@pytest.mark.unit
def test_independent_class_checks_and_conservation_invariant() -> None:
    # Confirmed historical CAS across Dec 4 + Dec 7 isolates OHLC error & dup in closing_auction.
    candles = [
        *_session(date(2026, 12, 4), start=time(9, 15), end=time(15, 10)),
        CandleRecord(datetime(2026, 12, 4, 15, 15, tzinfo=IST), 100.0, 99.0, 98.0, 99.5, 0),
        CandleRecord(datetime(2026, 12, 4, 15, 20, tzinfo=IST), 100.0, 100.0, 100.0, 100.0, 0),
        CandleRecord(datetime(2026, 12, 4, 15, 25, tzinfo=IST), 100.0, 101.0, 99.0, 100.5, 500),
        *_session(date(2026, 12, 7), start=time(9, 15), end=time(15, 25)),
        CandleRecord(datetime(2026, 12, 7, 15, 30, tzinfo=IST), 100.0, 100.0, 100.0, 100.0, 0),
        CandleRecord(datetime(2026, 12, 7, 15, 35, tzinfo=IST), 100.0, 101.0, 99.0, 100.5, 800),
        CandleRecord(datetime(2026, 12, 7, 15, 35, tzinfo=IST), 100.0, 101.0, 99.0, 100.5, 800),
    ]
    report = validate_candles(
        candles,
        from_date=date(2026, 12, 4),
        to_date=date(2026, 12, 7),
        calendar=ExchangeCalendar(calendar_complete=True),
        cas_eligible=True,
        historical_cas_eligibility_confirmed=True,
    )

    assert report.is_valid is False
    assert report.session_schedule_ids == (
        "nse_eq_cas_2026_08_03_to_2026_12_06_v2",
        "nse_eq_cas_from_2026_12_07_v2",
    )
    assert report.continuous_session.session_class == SESSION_CLASS_CONTINUOUS
    assert report.continuous_session.accepted_records == 147
    assert report.continuous_session.ohlc_error_count == 0
    assert report.continuous_session.duplicate_timestamps == ()
    assert report.continuous_session.coverage_status == "COMPLETE"

    assert report.closing_auction_session.session_class == SESSION_CLASS_CLOSING_AUCTION
    assert report.closing_auction_session.total_records == 6
    assert report.closing_auction_session.accepted_records == 3
    assert report.closing_auction_session.rejected_records == 3
    assert report.closing_auction_session.ohlc_error_count == 1
    assert report.closing_auction_session.duplicate_timestamps == ("2026-12-07T15:35:00+05:30",)
    # Both 2026-12-04 15:15 (invalid OHLC), 2026-12-04 15:30 (absent), and 2026-12-07 15:35 (dup).
    assert report.closing_auction_missing_intervals == (
        "2026-12-04T15:15:00+05:30",
        "2026-12-04T15:30:00+05:30",
        "2026-12-07T15:35:00+05:30",
    )
    assert report.unclassified_extended_session.session_class == SESSION_CLASS_UNCLASSIFIED_EXTENDED
    assert (
        report.continuous_session.total_records
        + report.closing_auction_session.total_records
        + report.unclassified_extended_session.total_records
        == report.total_records
    )
    assert (
        report.continuous_session.accepted_records
        + report.closing_auction_session.accepted_records
        + report.unclassified_extended_session.accepted_records
        == report.accepted_records
    )
    assert (
        report.continuous_session.rejected_records
        + report.closing_auction_session.rejected_records
        + report.unclassified_extended_session.rejected_records
        == report.rejected_records
    )
