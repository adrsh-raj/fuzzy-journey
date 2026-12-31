"""Unit tests for Phase 1 OHLCV candle validation, sessions, and whole-day coverage."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from fuzzy_journey.data.models import CandleRecord
from fuzzy_journey.data.validation import ExchangeCalendar, validate_candles

IST = ZoneInfo("Asia/Kolkata")


def _session(
    trading_date: date,
    *,
    start: time = time(9, 15),
    end: time = time(15, 25),
    skip_times: set[time] | None = None,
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
                    volume=1000,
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
    assert any(issue.code == "NO_DATA" and issue.severity == "error" for issue in report.issues)


@pytest.mark.unit
def test_valid_full_nse_sessions_with_authoritative_calendar_pass() -> None:
    # 2026-12-01 (Tue) and 2026-12-02 (Wed), 75 bars each.
    candles = _session(date(2026, 12, 1)) + _session(date(2026, 12, 2))
    cal = ExchangeCalendar(calendar_complete=True)
    report = validate_candles(
        candles,
        from_date=date(2026, 12, 1),
        to_date=date(2026, 12, 2),
        calendar=cal,
    )

    assert report.is_valid is True
    assert report.coverage_status == "COMPLETE"
    assert report.total_records == 150
    assert report.accepted_records == 150
    assert report.rejected_records == 0
    assert report.missing_trading_dates == ()
    assert report.expected_missing_intervals == ()
    assert report.issues == ()


@pytest.mark.unit
def test_whole_missing_trading_day_detected_and_unverified_calendar_honest() -> None:
    # Mon 2026-12-07 complete, Tue 2026-12-08 MISSING, Wed 2026-12-09 complete.
    candles = _session(date(2026, 12, 7)) + _session(date(2026, 12, 9))

    # Without complete calendar -> NOT_ASSESSED (never falsely claims COMPLETE).
    unverified = validate_candles(
        candles,
        from_date=date(2026, 12, 7),
        to_date=date(2026, 12, 9),
    )
    assert unverified.coverage_status == "NOT_ASSESSED"
    assert unverified.missing_trading_dates == ("2026-12-08",)
    assert any(issue.code == "MISSING_OR_UNVERIFIED_TRADING_DAY" for issue in unverified.issues)

    # With authoritative calendar -> INCOMPLETE and error.
    strict = validate_candles(
        candles,
        from_date=date(2026, 12, 7),
        to_date=date(2026, 12, 9),
        calendar=ExchangeCalendar(calendar_complete=True),
    )
    assert strict.is_valid is False
    assert strict.coverage_status == "INCOMPLETE"
    assert strict.missing_trading_dates == ("2026-12-08",)
    assert any(
        issue.code == "MISSING_TRADING_DAY" and issue.severity == "error" for issue in strict.issues
    )


@pytest.mark.unit
def test_weekends_holidays_and_special_sessions_handled_honestly() -> None:
    # Friday 2026-12-04, skip Sat/Sun + Monday holiday, Tuesday 2026-12-08.
    candles = _session(date(2026, 12, 4)) + _session(date(2026, 12, 8))
    cal = ExchangeCalendar(holidays=frozenset({date(2026, 12, 7)}), calendar_complete=True)
    report = validate_candles(
        candles,
        from_date=date(2026, 12, 4),
        to_date=date(2026, 12, 8),
        calendar=cal,
    )
    assert report.is_valid is True
    assert report.coverage_status == "COMPLETE"
    assert report.missing_trading_dates == ()

    # Special evening session on a Sunday passes ONLY when explicitly configured.
    sunday = date(2026, 12, 6)
    special_bars = _session(sunday, start=time(18, 0), end=time(18, 55))
    rejected = validate_candles(special_bars)
    assert rejected.is_valid is False
    assert rejected.accepted_records == 0
    assert rejected.rejected_records == len(special_bars)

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

    mixed = [
        *pre_open,
        CandleRecord(datetime(2026, 12, 1, 9, 15, tzinfo=IST), 100.0, 101.0, 99.0, 100.5, 10),
    ]
    report_mixed = validate_candles(mixed)
    assert report_mixed.is_valid is False
    assert report_mixed.accepted_records == 1
    assert report_mixed.rejected_records == 2


@pytest.mark.unit
def test_intraday_missing_interval_reported_without_autofill() -> None:
    candles = _session(date(2026, 12, 1), skip_times={time(10, 0), time(10, 5)})
    report = validate_candles(
        candles,
        from_date=date(2026, 12, 1),
        to_date=date(2026, 12, 1),
        calendar=ExchangeCalendar(calendar_complete=True),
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
