"""Auditable Phase 1 validation for 5-minute NSE cash-equity OHLCV candles.

Never auto-fills missing bars and never silently discards corrupt records.
- Empty requested samples fail validation with ``NO_DATA``.
- Regular-session violations reject rows by default unless explicitly covered
  by ``ExchangeCalendar.special_sessions``.
- Duplicate rows are excluded from ``accepted_records``.
- Whole-day coverage checks use the requested ``[from_date, to_date]`` window
  and report ``coverage_status="NOT_ASSESSED"`` whenever the provided exchange
  calendar cannot prove which weekdays were trading sessions.
"""

from __future__ import annotations

import itertools
import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from fuzzy_journey.data.models import CandleRecord

DEFAULT_EXCHANGE_TIMEZONE = "Asia/Kolkata"
DEFAULT_SESSION_START = time(9, 15)
# Last 5-minute bar in the 09:15-15:30 IST regular session starts at 15:25.
DEFAULT_SESSION_END = time(15, 25)


@dataclass(frozen=True)
class ExchangeCalendar:
    """Explicit exchange-calendar input for coverage and special-session validation.

    Set ``calendar_complete=True`` (or supply ``known_trading_dates``) only when
    the caller can prove all NSE holidays and special sessions inside the
    requested date range. Otherwise coverage is reported as ``NOT_ASSESSED``.
    """

    holidays: frozenset[date] = frozenset()
    known_trading_dates: frozenset[date] | None = None
    special_sessions: Mapping[date, tuple[time, time]] = field(default_factory=dict)
    calendar_complete: bool = False


@dataclass(frozen=True)
class ValidationIssue:
    """Single validation finding attached to an auditable report."""

    severity: str  # "error" or "warning"
    code: str
    index: int | None
    timestamp: str | None
    message: str

    def to_dict(self) -> dict[str, object]:
        """Serialize to a JSON-compatible dictionary."""
        return asdict(self)


@dataclass(frozen=True)
class ValidationReport:
    """Auditable validation summary for a batch of fetched candles."""

    is_valid: bool
    total_records: int
    accepted_records: int
    rejected_records: int
    received_order: str
    received_chronological: bool
    sorted_for_validation: bool
    coverage_status: str  # "NO_DATA", "NOT_ASSESSED", "COMPLETE", "INCOMPLETE"
    requested_from_date: str | None
    requested_to_date: str | None
    observed_trading_dates: tuple[str, ...]
    missing_trading_dates: tuple[str, ...]
    duplicate_timestamps: tuple[str, ...]
    off_grid_timestamps: tuple[str, ...]
    outside_session_timestamps: tuple[str, ...]
    expected_missing_intervals: tuple[str, ...]
    issues: tuple[ValidationIssue, ...]

    def to_dict(self) -> dict[str, object]:
        """Serialize to a JSON-compatible dictionary."""
        return {
            "is_valid": self.is_valid,
            "total_records": self.total_records,
            "accepted_records": self.accepted_records,
            "rejected_records": self.rejected_records,
            "received_order": self.received_order,
            "received_chronological": self.received_chronological,
            "sorted_for_validation": self.sorted_for_validation,
            "coverage_status": self.coverage_status,
            "requested_from_date": self.requested_from_date,
            "requested_to_date": self.requested_to_date,
            "observed_trading_dates": list(self.observed_trading_dates),
            "missing_trading_dates": list(self.missing_trading_dates),
            "duplicate_timestamps": list(self.duplicate_timestamps),
            "off_grid_timestamps": list(self.off_grid_timestamps),
            "outside_session_timestamps": list(self.outside_session_timestamps),
            "expected_missing_intervals": list(self.expected_missing_intervals),
            "issues": [issue.to_dict() for issue in self.issues],
        }


def _is_valid_price(value: object) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
        and float(value) > 0.0
    )


def _detect_order(timestamps: Sequence[datetime]) -> tuple[str, bool]:
    if not timestamps:
        return "empty", True
    if len(timestamps) == 1:
        return "ascending", True
    non_decreasing = all(a <= b for a, b in itertools.pairwise(timestamps))
    if non_decreasing:
        return "ascending", True
    non_increasing = all(a >= b for a, b in itertools.pairwise(timestamps))
    if non_increasing:
        return "descending", False
    return "unsorted", False


def _expected_session_slots(
    trading_date: date, *, start: time, end: time, step_min: int, tz: ZoneInfo
) -> list[datetime]:
    current = datetime.combine(trading_date, start, tzinfo=tz)
    stop = datetime.combine(trading_date, end, tzinfo=tz)
    step = timedelta(minutes=step_min)
    slots: list[datetime] = []
    while current <= stop:
        slots.append(current)
        current += step
    return slots


def _date_range(start: date, end: date) -> list[date]:
    days: list[date] = []
    current = start
    while current <= end:
        days.append(current)
        current += timedelta(days=1)
    return days


def validate_candles(
    candles: Sequence[CandleRecord],
    *,
    expected_timezone: str = DEFAULT_EXCHANGE_TIMEZONE,
    interval_minutes: int = 5,
    session_start: time = DEFAULT_SESSION_START,
    session_end: time = DEFAULT_SESSION_END,
    holidays: frozenset[date] = frozenset(),
    calendar: ExchangeCalendar | None = None,
    from_date: date | None = None,
    to_date: date | None = None,
    require_chronological: bool = True,
    sorted_for_validation: bool = False,
) -> ValidationReport:
    """Validate OHLCV candles against Phase 1 data-quality and coverage invariants."""
    tz = ZoneInfo(expected_timezone)
    expected_offset = datetime(2025, 1, 2, 9, 15, tzinfo=tz).utcoffset()
    cal = calendar if calendar is not None else ExchangeCalendar(holidays=holidays)
    all_holidays = cal.holidays | holidays

    req_from = from_date.isoformat() if from_date is not None else None
    req_to = to_date.isoformat() if to_date is not None else None

    if not candles:
        return ValidationReport(
            is_valid=False,
            total_records=0,
            accepted_records=0,
            rejected_records=0,
            received_order="empty",
            received_chronological=True,
            sorted_for_validation=sorted_for_validation,
            coverage_status="NO_DATA",
            requested_from_date=req_from,
            requested_to_date=req_to,
            observed_trading_dates=(),
            missing_trading_dates=(),
            duplicate_timestamps=(),
            off_grid_timestamps=(),
            outside_session_timestamps=(),
            expected_missing_intervals=(),
            issues=(
                ValidationIssue(
                    "error",
                    "NO_DATA",
                    None,
                    None,
                    "Historical response returned 0 candles for the requested window.",
                ),
            ),
        )

    issues: list[ValidationIssue] = []
    rejected_indices: set[int] = set()
    parsed_timestamps: list[datetime] = []
    indices_by_timestamp: dict[str, list[int]] = defaultdict(list)
    off_grid: list[str] = []
    outside_session: list[str] = []
    valid_session_slots_by_date: dict[date, set[datetime]] = {}
    session_bounds_by_date: dict[date, tuple[time, time]] = {}

    for index, candle in enumerate(candles):
        row_has_error = False
        raw_ts: object = candle.timestamp
        if not isinstance(raw_ts, datetime):
            issues.append(
                ValidationIssue(
                    "error", "INVALID_TIMESTAMP_TYPE", index, None, "Timestamp must be datetime."
                )
            )
            rejected_indices.add(index)
            continue

        ts_str = raw_ts.isoformat()
        if raw_ts.tzinfo is None or raw_ts.utcoffset() is None:
            issues.append(
                ValidationIssue(
                    "error",
                    "MISSING_TIMEZONE",
                    index,
                    ts_str,
                    f"Timestamp lacks timezone info (expected {expected_timezone}).",
                )
            )
            row_has_error = True
        elif raw_ts.utcoffset() != expected_offset:
            issues.append(
                ValidationIssue(
                    "error",
                    "UNEXPECTED_TIMEZONE",
                    index,
                    ts_str,
                    f"Timestamp offset does not match {expected_timezone}.",
                )
            )
            row_has_error = True

        localized = raw_ts.astimezone(tz) if raw_ts.tzinfo is not None else None
        if localized is not None:
            parsed_timestamps.append(localized)
            indices_by_timestamp[localized.isoformat()].append(index)

            on_grid = (
                localized.minute % interval_minutes == 0
                and localized.second == 0
                and localized.microsecond == 0
            )
            if not on_grid:
                off_grid.append(ts_str)
                issues.append(
                    ValidationIssue(
                        "error",
                        "OFF_INTERVAL_BOUNDARY",
                        index,
                        ts_str,
                        f"Timestamp does not align with {interval_minutes}-minute boundary.",
                    )
                )
                row_has_error = True

            bar_date = localized.date()
            bar_time = localized.timetz().replace(tzinfo=None)
            special_bounds = cal.special_sessions.get(bar_date)
            if special_bounds is not None:
                eff_start, eff_end = special_bounds
                is_trading_day = True
            else:
                eff_start, eff_end = session_start, session_end
                is_trading_day = bar_date.weekday() < 5 and bar_date not in all_holidays

            if not is_trading_day or bar_time < eff_start or bar_time > eff_end:
                outside_session.append(ts_str)
                issues.append(
                    ValidationIssue(
                        "error",
                        "OUTSIDE_REGULAR_SESSION",
                        index,
                        ts_str,
                        "Timestamp falls outside configured NSE equity session "
                        "(use ExchangeCalendar.special_sessions for exceptional sessions).",
                    )
                )
                row_has_error = True
            elif on_grid:
                session_bounds_by_date[bar_date] = (eff_start, eff_end)
                valid_session_slots_by_date.setdefault(bar_date, set()).add(localized)

        price_fields = (
            ("open", candle.open),
            ("high", candle.high),
            ("low", candle.low),
            ("close", candle.close),
        )
        prices_ok = True
        for field_name, price in price_fields:
            if not _is_valid_price(price):
                issues.append(
                    ValidationIssue(
                        "error",
                        "INVALID_PRICE",
                        index,
                        ts_str,
                        f"Price field '{field_name}' must be a finite positive number.",
                    )
                )
                prices_ok = False
                row_has_error = True

        if prices_ok:
            if candle.high < max(candle.open, candle.close):
                issues.append(
                    ValidationIssue(
                        "error",
                        "HIGH_BELOW_OPEN_CLOSE",
                        index,
                        ts_str,
                        "high must be >= max(open, close).",
                    )
                )
                row_has_error = True
            if candle.low > min(candle.open, candle.close):
                issues.append(
                    ValidationIssue(
                        "error",
                        "LOW_ABOVE_OPEN_CLOSE",
                        index,
                        ts_str,
                        "low must be <= min(open, close).",
                    )
                )
                row_has_error = True
            if candle.high < candle.low:
                issues.append(
                    ValidationIssue(
                        "error",
                        "HIGH_BELOW_LOW",
                        index,
                        ts_str,
                        "high must be >= low.",
                    )
                )
                row_has_error = True

        if (
            isinstance(candle.volume, bool)
            or not isinstance(candle.volume, int)
            or candle.volume < 0
        ):
            issues.append(
                ValidationIssue(
                    "error",
                    "INVALID_VOLUME",
                    index,
                    ts_str,
                    "volume must be a non-negative integer.",
                )
            )
            row_has_error = True

        if candle.open_interest is not None and (
            isinstance(candle.open_interest, bool)
            or not isinstance(candle.open_interest, int)
            or candle.open_interest < 0
        ):
            issues.append(
                ValidationIssue(
                    "error",
                    "INVALID_OPEN_INTEREST",
                    index,
                    ts_str,
                    "open_interest must be a non-negative integer when provided.",
                )
            )
            row_has_error = True

        if row_has_error:
            rejected_indices.add(index)

    received_order, received_chronological = _detect_order(parsed_timestamps)
    if not received_chronological:
        issues.append(
            ValidationIssue(
                "error" if require_chronological else "warning",
                "NOT_CHRONOLOGICAL",
                None,
                None,
                f"Candles are not in ascending chronological order (observed: {received_order}).",
            )
        )

    duplicates = tuple(sorted(ts for ts, idxs in indices_by_timestamp.items() if len(idxs) > 1))
    for dup in duplicates:
        for idx in indices_by_timestamp[dup]:
            rejected_indices.add(idx)
        issues.append(
            ValidationIssue(
                "error",
                "DUPLICATE_TIMESTAMP",
                None,
                dup,
                "Duplicate candle timestamp detected; all colliding rows excluded from accepted.",
            )
        )

    observed_dates = tuple(sorted(d.isoformat() for d in valid_session_slots_by_date))
    missing_intervals: list[str] = []
    for trading_date in sorted(valid_session_slots_by_date):
        eff_start, eff_end = session_bounds_by_date[trading_date]
        observed = valid_session_slots_by_date[trading_date]
        for slot in _expected_session_slots(
            trading_date,
            start=eff_start,
            end=eff_end,
            step_min=interval_minutes,
            tz=tz,
        ):
            if slot not in observed:
                missing_intervals.append(slot.isoformat())

    if missing_intervals:
        issues.append(
            ValidationIssue(
                "warning",
                "MISSING_INTRADAY_INTERVALS",
                None,
                None,
                f"{len(missing_intervals)} expected intraday {interval_minutes}m intervals missing "
                "(not auto-filled; verify partial sessions or unconfigured holidays).",
            )
        )

    missing_trading_dates: list[str] = []
    calendar_authoritative = cal.calendar_complete or cal.known_trading_dates is not None
    if from_date is not None and to_date is not None and from_date <= to_date:
        for day in _date_range(from_date, to_date):
            if day in cal.special_sessions:
                expected_day = True
            elif cal.known_trading_dates is not None:
                expected_day = day in cal.known_trading_dates
            else:
                expected_day = day.weekday() < 5 and day not in all_holidays
            if expected_day and day not in valid_session_slots_by_date:
                missing_trading_dates.append(day.isoformat())

        if missing_trading_dates:
            if calendar_authoritative:
                issues.append(
                    ValidationIssue(
                        "error",
                        "MISSING_TRADING_DAY",
                        None,
                        None,
                        f"{len(missing_trading_dates)} expected trading day(s) completely absent: "
                        f"{', '.join(missing_trading_dates)}.",
                    )
                )
            else:
                issues.append(
                    ValidationIssue(
                        "warning",
                        "MISSING_OR_UNVERIFIED_TRADING_DAY",
                        None,
                        None,
                        f"{len(missing_trading_dates)} weekday(s) absent without a complete "
                        f"exchange calendar: {', '.join(missing_trading_dates)}.",
                    )
                )

        if not calendar_authoritative:
            coverage_status = "NOT_ASSESSED"
        elif missing_trading_dates or missing_intervals:
            coverage_status = "INCOMPLETE"
        else:
            coverage_status = "COMPLETE"
    else:
        coverage_status = "NOT_ASSESSED"

    has_error = any(issue.severity == "error" for issue in issues)
    total_records = len(candles)
    rejected_count = len(rejected_indices)
    return ValidationReport(
        is_valid=not has_error,
        total_records=total_records,
        accepted_records=total_records - rejected_count,
        rejected_records=rejected_count,
        received_order=received_order,
        received_chronological=received_chronological,
        sorted_for_validation=sorted_for_validation,
        coverage_status=coverage_status,
        requested_from_date=req_from,
        requested_to_date=req_to,
        observed_trading_dates=observed_dates,
        missing_trading_dates=tuple(missing_trading_dates),
        duplicate_timestamps=duplicates,
        off_grid_timestamps=tuple(off_grid),
        outside_session_timestamps=tuple(outside_session),
        expected_missing_intervals=tuple(missing_intervals),
        issues=tuple(issues),
    )
