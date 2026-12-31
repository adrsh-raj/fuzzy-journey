"""Unit tests for Phase 1 OHLCV candle validation and holiday-aware gap reporting."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from fuzzy_journey.data.models import CandleRecord
from fuzzy_journey.data.validation import validate_candles

IST = ZoneInfo("Asia/Kolkata")


def _full_day(trading_date: date, *, skip_times: set[time] | None = None) -> list[CandleRecord]:
    skip = skip_times or set()
    rows: list[CandleRecord] = []
    current = datetime.combine(trading_date, time(9, 15), tzinfo=IST)
    stop = datetime.combine(trading_date, time(15, 25), tzinfo=IST)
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
def test_valid_full_nse_session_passes_with_zero_gaps() -> None:
    # 2026-12-01 (Tue) and 2026-12-02 (Wed), 75 bars each.
    candles = _full_day(date(2026, 12, 1)) + _full_day(date(2026, 12, 2))
    report = validate_candles(candles)

    assert report.is_valid is True
    assert report.total_records == 150
    assert report.accepted_records == 150
    assert report.rejected_records == 0
    assert report.received_order == "ascending"
    assert report.received_chronological is True
    assert report.duplicate_timestamps == ()
    assert report.expected_missing_intervals == ()
    assert report.issues == ()


@pytest.mark.unit
def test_weekends_and_holidays_are_not_reported_as_missing_candles() -> None:
    # Friday 2026-12-04 -> skip Sat/Sun + Monday holiday -> Tuesday 2026-12-08.
    candles = _full_day(date(2026, 12, 4)) + _full_day(date(2026, 12, 8))
    report = validate_candles(candles, holidays=frozenset({date(2026, 12, 7)}))

    assert report.is_valid is True
    assert report.expected_missing_intervals == ()


@pytest.mark.unit
def test_intraday_missing_interval_reported_without_autofill() -> None:
    candles = _full_day(date(2026, 12, 1), skip_times={time(10, 0), time(10, 5)})
    report = validate_candles(candles)

    assert report.is_valid is True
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
    assert "INVALID_PRICE" in codes
    assert "HIGH_BELOW_OPEN_CLOSE" in codes
    assert "LOW_ABOVE_OPEN_CLOSE" in codes
    assert "INVALID_VOLUME" in codes
    assert "OFF_INTERVAL_BOUNDARY" in codes
    assert "UNEXPECTED_TIMEZONE" in codes
    assert "MISSING_TIMEZONE" in codes


@pytest.mark.unit
def test_duplicates_and_non_chronological_order_detected() -> None:
    t1 = datetime(2026, 12, 1, 9, 15, tzinfo=IST)
    t2 = datetime(2026, 12, 1, 9, 20, tzinfo=IST)
    candles = [
        CandleRecord(t2, 100.0, 101.0, 99.0, 100.5, 10),
        CandleRecord(t1, 100.0, 101.0, 99.0, 100.5, 10),
        CandleRecord(t1, 100.0, 101.0, 99.0, 100.5, 10),
    ]
    report = validate_candles(candles)

    assert report.is_valid is False
    assert report.received_order == "descending"
    assert report.received_chronological is False
    assert report.duplicate_timestamps == ("2026-12-01T09:15:00+05:30",)
