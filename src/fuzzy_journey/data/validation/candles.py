"""Auditable Phase 1 validation for 5-minute NSE cash-equity OHLCV candles.

Implements Option A v2 Closing Auction Session (CAS) remediation:
- Resolves a versioned, date-effective ``SessionSchedule`` per date from
  ``fuzzy_journey.data.validation.schedules``:
  - ``< 2026-08-03``: pre-CAS regular session (``09:15..15:25``, ``NOT_APPLICABLE``).
  - ``>= 2026-08-03`` confirmed: definitive legacy CAS (through ``2026-12-06``),
    revised CAS (from ``2026-12-07``), or non-CAS schedule.
  - ``>= 2026-08-03`` unconfirmed (``NOT_ASSESSED``): only the guaranteed
    continuous window is classified as ``continuous``; the differing CAS-vs-non-CAS
    window is held in ``unclassified_extended`` (never asserted as confirmed
    ``continuous`` or ``closing_auction``) and recorded separately in
    ``ambiguous_cas_window_timestamps``.
- Uses ``ExchangeCalendar.known_trading_dates`` consistently for BOTH per-candle
  date classification AND coverage date enumeration.
- Computes coverage and missing-interval statistics strictly from **accepted,
  unique, fully valid** rows (after OHLCV validation and duplicate rejection).
- Empty requested samples fail validation with ``NO_DATA``.
- Hard out-of-session rows are rejected with ``OUTSIDE_REGULAR_SESSION``.
"""

from __future__ import annotations

import itertools
import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta
from types import MappingProxyType
from zoneinfo import ZoneInfo

from fuzzy_journey.data.models import CandleRecord
from fuzzy_journey.data.validation.schedules import (
    CAS_INITIAL_EFFECTIVE_DATE,
    SESSION_CLASS_CLOSING_AUCTION,
    SESSION_CLASS_CONTINUOUS,
    SESSION_CLASS_UNCLASSIFIED_EXTENDED,
    SESSION_CLASSIFICATION_VERSION,
    SessionSchedule,
    classify_bar_time,
    is_ambiguous_cas_window_time,
    resolve_session_schedule,
)

DEFAULT_EXCHANGE_TIMEZONE = "Asia/Kolkata"
DEFAULT_SESSION_START = time(9, 15)
# Pre-CAS and non-CAS regular continuous 09:15-15:30 IST session (last 5m bar starts 15:25).
# CAS-eligible and unconfirmed dates >= 2026-08-03 use schedules.py.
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

    def __post_init__(self) -> None:
        if not isinstance(self.calendar_complete, bool):
            raise TypeError("calendar_complete must be an actual bool.")
        for name, values in (
            ("holidays", self.holidays),
            ("known_trading_dates", self.known_trading_dates),
        ):
            if values is None:
                continue
            if not isinstance(values, (set, frozenset, tuple, list)):
                raise TypeError(f"{name} must be a collection of date objects.")
            if any(not isinstance(value, date) or isinstance(value, datetime) for value in values):
                raise TypeError(f"{name} must contain date-only values, not datetime values.")
            object.__setattr__(self, name, frozenset(values))
        if not isinstance(self.special_sessions, Mapping):
            raise TypeError("special_sessions must be a mapping.")
        frozen_specials: dict[date, tuple[time, time]] = {}
        for day, bounds in self.special_sessions.items():
            if not isinstance(day, date) or isinstance(day, datetime):
                raise TypeError("special_sessions keys must be date-only values.")
            if (
                isinstance(bounds, (str, bytes, bytearray))
                or not isinstance(bounds, Sequence)
                or len(bounds) != 2
            ):
                raise TypeError(
                    f"special_sessions[{day.isoformat()}] must be a (start, end) pair."
                )
            start, end = bounds
            if not isinstance(start, time) or not isinstance(end, time):
                raise TypeError("special-session bounds must be datetime.time values.")
            if start.tzinfo is not None or end.tzinfo is not None:
                raise ValueError("special-session times must be naive Asia/Kolkata local times.")
            if end < start:
                raise ValueError("special-session end must not precede its start.")
            for label, bound in (("start", start), ("end", end)):
                if (
                    bound.minute % 5 != 0
                    or bound.second != 0
                    or bound.microsecond != 0
                ):
                    raise ValueError(
                        f"special-session {label} must align to the 5-minute bar grid."
                    )
            frozen_specials[day] = (start, end)
        object.__setattr__(self, "special_sessions", MappingProxyType(frozen_specials))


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
class SessionClassReport:
    """Independent validation statistics for one classified session class."""

    session_class: str
    total_records: int
    accepted_records: int
    rejected_records: int
    zero_volume_records: int
    ohlc_error_count: int
    duplicate_timestamps: tuple[str, ...]
    off_grid_timestamps: tuple[str, ...]
    first_timestamp: str | None
    last_timestamp: str | None
    observed_dates: tuple[str, ...]
    expected_missing_intervals: tuple[str, ...]
    coverage_status: str

    def to_dict(self) -> dict[str, object]:
        """Serialize to a JSON-compatible dictionary."""
        return {
            "session_class": self.session_class,
            "total_records": self.total_records,
            "accepted_records": self.accepted_records,
            "rejected_records": self.rejected_records,
            "zero_volume_records": self.zero_volume_records,
            "ohlc_error_count": self.ohlc_error_count,
            "duplicate_timestamps": list(self.duplicate_timestamps),
            "off_grid_timestamps": list(self.off_grid_timestamps),
            "first_timestamp": self.first_timestamp,
            "last_timestamp": self.last_timestamp,
            "observed_dates": list(self.observed_dates),
            "expected_missing_intervals": list(self.expected_missing_intervals),
            "coverage_status": self.coverage_status,
        }


@dataclass(frozen=True)
class ValidationReport:
    """Auditable validation summary with independent continuous and CAS statistics."""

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
    session_classification_version: str
    session_schedule_ids: tuple[str, ...]
    session_schedule_sources: tuple[str, ...]
    cas_eligible: bool | None
    cas_eligible_status: str
    cas_eligible_as_of_date: str | None
    historical_cas_eligibility_status: str
    continuous_session: SessionClassReport
    closing_auction_session: SessionClassReport
    unclassified_extended_session: SessionClassReport
    closing_auction_missing_intervals: tuple[str, ...]
    ambiguous_cas_window_timestamps: tuple[str, ...] = ()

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
            "ambiguous_cas_window_timestamps": list(self.ambiguous_cas_window_timestamps),
            "expected_missing_intervals": list(self.expected_missing_intervals),
            "closing_auction_missing_intervals": list(self.closing_auction_missing_intervals),
            "session_classification_version": self.session_classification_version,
            "session_schedule_ids": list(self.session_schedule_ids),
            "session_schedule_sources": list(self.session_schedule_sources),
            "cas_eligible": self.cas_eligible,
            "cas_eligible_status": self.cas_eligible_status,
            "cas_eligible_as_of_date": self.cas_eligible_as_of_date,
            "historical_cas_eligibility_status": self.historical_cas_eligibility_status,
            "continuous_session": self.continuous_session.to_dict(),
            "closing_auction_session": self.closing_auction_session.to_dict(),
            "unclassified_extended_session": self.unclassified_extended_session.to_dict(),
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


def _is_expected_trading_day(
    day: date,
    cal: ExchangeCalendar,
    all_holidays: frozenset[date],
) -> bool:
    if day in cal.special_sessions:
        return True
    if day.weekday() >= 5:
        return False
    if cal.known_trading_dates is not None:
        return day in cal.known_trading_dates and day not in all_holidays
    return day.weekday() < 5 and day not in all_holidays


def _empty_class_report(session_class: str, *, coverage_status: str) -> SessionClassReport:
    return SessionClassReport(
        session_class=session_class,
        total_records=0,
        accepted_records=0,
        rejected_records=0,
        zero_volume_records=0,
        ohlc_error_count=0,
        duplicate_timestamps=(),
        off_grid_timestamps=(),
        first_timestamp=None,
        last_timestamp=None,
        observed_dates=(),
        expected_missing_intervals=(),
        coverage_status=coverage_status,
    )


def _default_cas_status(cas_eligible: bool | None) -> str:
    if cas_eligible is True:
        return "eligible"
    if cas_eligible is False:
        return "not_eligible"
    return "missing"


def _aggregate_eligibility_status(
    statuses: set[str],
    *,
    cas_eligible: bool | None,
    historical_confirmed: bool,
    from_date: date | None,
    to_date: date | None,
) -> str:
    if not statuses:
        if to_date is not None and to_date < CAS_INITIAL_EFFECTIVE_DATE:
            return "NOT_APPLICABLE"
        if cas_eligible is None:
            return "NOT_ASSESSED"
        if historical_confirmed:
            return "CONFIRMED_ELIGIBLE" if cas_eligible else "CONFIRMED_NOT_ELIGIBLE"
        if from_date is not None and from_date < CAS_INITIAL_EFFECTIVE_DATE:
            return "NOT_ASSESSED"
        return "NOT_ASSESSED"
    if len(statuses) == 1:
        return next(iter(statuses))
    return "MIXED"


def _unique_schedule_metadata(
    schedules: Sequence[SessionSchedule],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    ids: list[str] = []
    seen_ids: set[str] = set()
    sources: list[str] = []
    seen_sources: set[str] = set()
    for schedule in schedules:
        if schedule.schedule_id not in seen_ids:
            seen_ids.add(schedule.schedule_id)
            ids.append(schedule.schedule_id)
        if schedule.source not in seen_sources:
            seen_sources.add(schedule.source)
            sources.append(schedule.source)
    return tuple(ids), tuple(sources)


def _build_class_report(
    session_class: str,
    *,
    indices: Sequence[int],
    rejected_indices: set[int],
    zero_volume_count: int,
    ohlc_error_count: int,
    timestamps: Sequence[datetime],
    duplicate_timestamps: Sequence[str],
    off_grid_timestamps: Sequence[str],
    observed_dates: Sequence[str],
    expected_missing_intervals: Sequence[str],
    coverage_status: str,
) -> SessionClassReport:
    total = len(indices)
    rejected = sum(1 for idx in indices if idx in rejected_indices)
    first_ts = min(timestamps).isoformat() if timestamps else None
    last_ts = max(timestamps).isoformat() if timestamps else None
    return SessionClassReport(
        session_class=session_class,
        total_records=total,
        accepted_records=total - rejected,
        rejected_records=rejected,
        zero_volume_records=zero_volume_count,
        ohlc_error_count=ohlc_error_count,
        duplicate_timestamps=tuple(sorted(duplicate_timestamps)),
        off_grid_timestamps=tuple(off_grid_timestamps),
        first_timestamp=first_ts,
        last_timestamp=last_ts,
        observed_dates=tuple(sorted(set(observed_dates))),
        expected_missing_intervals=tuple(expected_missing_intervals),
        coverage_status=coverage_status,
    )


def validate_candles(
    candles: Sequence[CandleRecord],
    *,
    expected_timezone: str = DEFAULT_EXCHANGE_TIMEZONE,
    interval_minutes: int = 5,
    session_start: time | None = None,
    session_end: time | None = None,
    holidays: frozenset[date] = frozenset(),
    calendar: ExchangeCalendar | None = None,
    from_date: date | None = None,
    to_date: date | None = None,
    require_chronological: bool = True,
    sorted_for_validation: bool = False,
    cas_eligible: bool | None = None,
    cas_eligible_status: str | None = None,
    cas_eligible_as_of_date: date | None = None,
    historical_cas_eligibility_confirmed: bool = False,
) -> ValidationReport:
    """Validate OHLCV candles with versioned CAS v2 schedules and usable-only coverage."""
    tz = ZoneInfo(expected_timezone)
    expected_offset = datetime(2025, 1, 2, 9, 15, tzinfo=tz).utcoffset()
    cal = calendar if calendar is not None else ExchangeCalendar(holidays=holidays)
    all_holidays = cal.holidays | holidays

    req_from = from_date.isoformat() if from_date is not None else None
    req_to = to_date.isoformat() if to_date is not None else None
    eff_cas_status = (
        cas_eligible_status
        if cas_eligible_status is not None
        else _default_cas_status(cas_eligible)
    )
    as_of_str = cas_eligible_as_of_date.isoformat() if cas_eligible_as_of_date else None

    if not candles:
        empty_schedules: list[SessionSchedule] = []
        empty_statuses: set[str] = set()
        if from_date is not None and to_date is not None and from_date <= to_date:
            for day in _date_range(from_date, to_date):
                if _is_expected_trading_day(day, cal, all_holidays):
                    resolved = resolve_session_schedule(
                        day,
                        cas_eligible=cas_eligible,
                        cas_eligible_as_of_date=cas_eligible_as_of_date,
                        historical_cas_eligibility_confirmed=historical_cas_eligibility_confirmed,
                        special_session_bounds=cal.special_sessions.get(day),
                        continuous_start_override=session_start,
                        continuous_end_override=session_end,
                    )
                    empty_schedules.append(resolved.schedule)
                    if resolved.schedule.cas_applicability != "special_override":
                        empty_statuses.add(resolved.eligibility_status)
        sched_ids, sched_sources = _unique_schedule_metadata(empty_schedules)
        hist_status = _aggregate_eligibility_status(
            empty_statuses,
            cas_eligible=cas_eligible,
            historical_confirmed=historical_cas_eligibility_confirmed,
            from_date=from_date,
            to_date=to_date,
        )
        has_cas_sched = any(s.closing_auction_start is not None for s in empty_schedules)
        if has_cas_sched:
            cas_cov = "NO_DATA"
        elif "NOT_ASSESSED" in empty_statuses or (
            not empty_statuses and hist_status == "NOT_ASSESSED"
        ):
            cas_cov = "NOT_ASSESSED"
        else:
            cas_cov = "NOT_APPLICABLE"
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
            session_classification_version=SESSION_CLASSIFICATION_VERSION,
            session_schedule_ids=sched_ids,
            session_schedule_sources=sched_sources,
            cas_eligible=cas_eligible,
            cas_eligible_status=eff_cas_status,
            cas_eligible_as_of_date=as_of_str,
            historical_cas_eligibility_status=hist_status,
            continuous_session=_empty_class_report(
                SESSION_CLASS_CONTINUOUS, coverage_status="NO_DATA"
            ),
            closing_auction_session=_empty_class_report(
                SESSION_CLASS_CLOSING_AUCTION, coverage_status=cas_cov
            ),
            unclassified_extended_session=_empty_class_report(
                SESSION_CLASS_UNCLASSIFIED_EXTENDED, coverage_status="NOT_APPLICABLE"
            ),
            closing_auction_missing_intervals=(),
            ambiguous_cas_window_timestamps=(),
        )

    issues: list[ValidationIssue] = []
    rejected_indices: set[int] = set()
    parsed_timestamps: list[datetime] = []
    indices_by_timestamp: dict[str, list[int]] = defaultdict(list)
    off_grid: list[str] = []
    outside_session: list[str] = []
    ambiguous_cas_window: list[str] = []
    ambiguous_indices: set[int] = set()

    schedules_by_date: dict[date, SessionSchedule] = {}
    eligibility_by_date: dict[date, str] = {}
    non_override_eligibility_statuses: set[str] = set()

    def _get_day_schedule(trading_date: date) -> tuple[SessionSchedule, str]:
        if trading_date not in schedules_by_date:
            resolved = resolve_session_schedule(
                trading_date,
                cas_eligible=cas_eligible,
                cas_eligible_as_of_date=cas_eligible_as_of_date,
                historical_cas_eligibility_confirmed=historical_cas_eligibility_confirmed,
                special_session_bounds=cal.special_sessions.get(trading_date),
                continuous_start_override=session_start,
                continuous_end_override=session_end,
            )
            schedules_by_date[trading_date] = resolved.schedule
            eligibility_by_date[trading_date] = resolved.eligibility_status
            if resolved.schedule.cas_applicability != "special_override":
                non_override_eligibility_statuses.add(resolved.eligibility_status)
        return schedules_by_date[trading_date], eligibility_by_date[trading_date]

    class_indices: dict[str, list[int]] = {
        SESSION_CLASS_CONTINUOUS: [],
        SESSION_CLASS_CLOSING_AUCTION: [],
        SESSION_CLASS_UNCLASSIFIED_EXTENDED: [],
    }
    class_timestamps: dict[str, list[datetime]] = {
        SESSION_CLASS_CONTINUOUS: [],
        SESSION_CLASS_CLOSING_AUCTION: [],
        SESSION_CLASS_UNCLASSIFIED_EXTENDED: [],
    }
    class_zero_volume: dict[str, int] = {
        SESSION_CLASS_CONTINUOUS: 0,
        SESSION_CLASS_CLOSING_AUCTION: 0,
        SESSION_CLASS_UNCLASSIFIED_EXTENDED: 0,
    }
    class_ohlc_errors: dict[str, int] = {
        SESSION_CLASS_CONTINUOUS: 0,
        SESSION_CLASS_CLOSING_AUCTION: 0,
        SESSION_CLASS_UNCLASSIFIED_EXTENDED: 0,
    }
    class_off_grid: dict[str, list[str]] = {
        SESSION_CLASS_CONTINUOUS: [],
        SESSION_CLASS_CLOSING_AUCTION: [],
        SESSION_CLASS_UNCLASSIFIED_EXTENDED: [],
    }
    unclassified_dates: set[str] = set()
    class_by_timestamp: dict[str, str] = {}
    # Deferred until OHLCV validation and duplicate detection finalize rejected_indices.
    slot_candidates: list[tuple[int, date, datetime, str]] = []

    for index, candle in enumerate(candles):
        row_has_error = False
        row_has_ohlc_error = False
        row_class = SESSION_CLASS_UNCLASSIFIED_EXTENDED
        raw_ts: object = candle.timestamp
        if not isinstance(raw_ts, datetime):
            issues.append(
                ValidationIssue(
                    "error", "INVALID_TIMESTAMP_TYPE", index, None, "Timestamp must be datetime."
                )
            )
            class_indices[row_class].append(index)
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
            iso_loc = localized.isoformat()
            indices_by_timestamp[iso_loc].append(index)

            bar_date = localized.date()
            bar_time = localized.timetz().replace(tzinfo=None)
            is_trading_day = _is_expected_trading_day(bar_date, cal, all_holidays)
            schedule, _ = _get_day_schedule(bar_date)
            row_class = (
                classify_bar_time(bar_time, schedule)
                if is_trading_day
                else SESSION_CLASS_UNCLASSIFIED_EXTENDED
            )
            class_by_timestamp[iso_loc] = row_class
            class_timestamps[row_class].append(localized)

            on_grid = (
                localized.minute % interval_minutes == 0
                and localized.second == 0
                and localized.microsecond == 0
            )
            if not on_grid:
                off_grid.append(ts_str)
                class_off_grid[row_class].append(ts_str)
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

            if row_class == SESSION_CLASS_UNCLASSIFIED_EXTENDED:
                unclassified_dates.add(bar_date.isoformat())
                if is_trading_day and is_ambiguous_cas_window_time(bar_time, schedule):
                    ambiguous_cas_window.append(ts_str)
                    ambiguous_indices.add(index)
                    issues.append(
                        ValidationIssue(
                            "error",
                            "UNCONFIRMED_CAS_WINDOW_NOT_ASSESSED",
                            index,
                            ts_str,
                            f"Timestamp falls in the unconfirmed CAS-vs-non-CAS window "
                            f"({schedule.ambiguous_wall_window}) under '{schedule.schedule_id}' "
                            f"(cas_eligible_status={eff_cas_status}); held in "
                            f"'{SESSION_CLASS_UNCLASSIFIED_EXTENDED}' without asserting "
                            "continuous or closing_auction.",
                        )
                    )
                else:
                    outside_session.append(ts_str)
                    issues.append(
                        ValidationIssue(
                            "error",
                            "OUTSIDE_REGULAR_SESSION",
                            index,
                            ts_str,
                            f"Timestamp classified as '{SESSION_CLASS_UNCLASSIFIED_EXTENDED}' "
                            f"outside schedule '{schedule.schedule_id}' "
                            f"(cas_eligible_status={eff_cas_status}; use "
                            "ExchangeCalendar.special_sessions for exceptional sessions).",
                        )
                    )
                row_has_error = True
            elif on_grid:
                slot_candidates.append((index, bar_date, localized, row_class))

        class_indices[row_class].append(index)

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
                row_has_ohlc_error = True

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
                row_has_ohlc_error = True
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
                row_has_ohlc_error = True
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
                row_has_ohlc_error = True

        if row_has_ohlc_error:
            class_ohlc_errors[row_class] += 1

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
        elif candle.volume == 0:
            class_zero_volume[row_class] += 1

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
    class_duplicates: dict[str, list[str]] = {
        SESSION_CLASS_CONTINUOUS: [],
        SESSION_CLASS_CLOSING_AUCTION: [],
        SESSION_CLASS_UNCLASSIFIED_EXTENDED: [],
    }
    for dup in duplicates:
        dup_class = class_by_timestamp.get(dup, SESSION_CLASS_UNCLASSIFIED_EXTENDED)
        class_duplicates[dup_class].append(dup)
        for idx in indices_by_timestamp[dup]:
            rejected_indices.add(idx)
        issues.append(
            ValidationIssue(
                "error",
                "DUPLICATE_TIMESTAMP",
                None,
                dup,
                f"Duplicate candle timestamp detected in '{dup_class}'; "
                "all colliding rows excluded from accepted.",
            )
        )

    # Populate usable coverage slots strictly from accepted, unique, fully valid rows.
    continuous_valid_slots_by_date: dict[date, set[datetime]] = {}
    cas_valid_slots_by_date: dict[date, set[datetime]] = {}
    for index, bar_date, localized, row_class in slot_candidates:
        if index in rejected_indices:
            continue
        if row_class == SESSION_CLASS_CONTINUOUS:
            continuous_valid_slots_by_date.setdefault(bar_date, set()).add(localized)
        elif row_class == SESSION_CLASS_CLOSING_AUCTION:
            cas_valid_slots_by_date.setdefault(bar_date, set()).add(localized)

    # Resolve schedules across expected trading dates in [from_date, to_date] as well.
    missing_trading_dates: list[str] = []
    calendar_authoritative = cal.calendar_complete or bool(cal.known_trading_dates)
    if from_date is not None and to_date is not None and from_date <= to_date:
        for day in _date_range(from_date, to_date):
            if _is_expected_trading_day(day, cal, all_holidays):
                _get_day_schedule(day)
                if day not in continuous_valid_slots_by_date:
                    missing_trading_dates.append(day.isoformat())

    # Continuous-session intraday missing intervals (accepted, unique, valid slots only).
    continuous_missing_intervals: list[str] = []
    for trading_date in sorted(continuous_valid_slots_by_date):
        schedule, _ = _get_day_schedule(trading_date)
        observed = continuous_valid_slots_by_date[trading_date]
        for slot in _expected_session_slots(
            trading_date,
            start=schedule.continuous_start,
            end=schedule.continuous_end,
            step_min=interval_minutes,
            tz=tz,
        ):
            if slot not in observed:
                continuous_missing_intervals.append(slot.isoformat())

    if continuous_missing_intervals:
        issues.append(
            ValidationIssue(
                "warning",
                "MISSING_INTRADAY_INTERVALS",
                None,
                None,
                f"{len(continuous_missing_intervals)} expected continuous {interval_minutes}m "
                "intervals missing usable accepted candles (not auto-filled).",
            )
        )

    # Closing-auction missing intervals tracked strictly separately (usable accepted slots only).
    cas_observed_or_expected_dates = sorted(
        set(continuous_valid_slots_by_date) | set(cas_valid_slots_by_date)
    )
    cas_missing_intervals: list[str] = []
    any_cas_schedule = False
    for trading_date in cas_observed_or_expected_dates:
        schedule, _ = _get_day_schedule(trading_date)
        if schedule.closing_auction_start is None or schedule.closing_auction_end is None:
            continue
        any_cas_schedule = True
        observed_cas = cas_valid_slots_by_date.get(trading_date, set())
        for slot in _expected_session_slots(
            trading_date,
            start=schedule.closing_auction_start,
            end=schedule.closing_auction_end,
            step_min=interval_minutes,
            tz=tz,
        ):
            if slot not in observed_cas:
                cas_missing_intervals.append(slot.isoformat())

    if any(sched.closing_auction_start is not None for sched in schedules_by_date.values()):
        any_cas_schedule = True

    if cas_missing_intervals:
        issues.append(
            ValidationIssue(
                "warning",
                "MISSING_CLOSING_AUCTION_INTERVALS",
                None,
                None,
                f"{len(cas_missing_intervals)} expected closing_auction {interval_minutes}m "
                "intervals missing usable accepted candles relative to documented CAS window.",
            )
        )

    if (
        from_date is not None
        and to_date is not None
        and from_date <= to_date
        and missing_trading_dates
    ):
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

    hist_status = _aggregate_eligibility_status(
        non_override_eligibility_statuses,
        cas_eligible=cas_eligible,
        historical_confirmed=historical_cas_eligibility_confirmed,
        from_date=from_date,
        to_date=to_date,
    )
    has_unassessed_cas = "NOT_ASSESSED" in non_override_eligibility_statuses

    if has_unassessed_cas:
        if cas_eligible is None:
            issues.append(
                ValidationIssue(
                    "warning",
                    "CAS_ELIGIBILITY_UNKNOWN",
                    None,
                    None,
                    f"Instrument cas_eligible status is '{eff_cas_status}'; "
                    "historical CAS applicability is NOT_ASSESSED and differing CAS-window "
                    "bars are held in 'unclassified_extended'.",
                )
            )
        else:
            issues.append(
                ValidationIssue(
                    "warning",
                    "HISTORICAL_CAS_ELIGIBILITY_UNCONFIRMED",
                    None,
                    None,
                    "BOD cas_eligible snapshot does not establish historical eligibility for all "
                    "evaluated dates >= 2026-08-03; differing CAS-window bars are held in "
                    "'unclassified_extended' and historical CAS applicability is NOT_ASSESSED.",
                )
            )

    if (
        from_date is not None
        and to_date is not None
        and from_date <= to_date
        and calendar_authoritative
    ):
        if has_unassessed_cas:
            continuous_coverage = "NOT_ASSESSED"
            coverage_status = "NOT_ASSESSED"
        elif missing_trading_dates or continuous_missing_intervals:
            continuous_coverage = "INCOMPLETE"
            coverage_status = "INCOMPLETE"
        else:
            continuous_coverage = "COMPLETE"
            coverage_status = "INCOMPLETE" if cas_missing_intervals else "COMPLETE"
    else:
        continuous_coverage = "NOT_ASSESSED"
        coverage_status = "NOT_ASSESSED"

    if not any_cas_schedule:
        cas_coverage = "NOT_ASSESSED" if has_unassessed_cas else "NOT_APPLICABLE"
    elif (
        from_date is None
        or to_date is None
        or from_date > to_date
        or not calendar_authoritative
        or has_unassessed_cas
    ):
        cas_coverage = "NOT_ASSESSED"
    elif cas_missing_intervals or missing_trading_dates:
        cas_coverage = "INCOMPLETE"
    else:
        cas_coverage = "COMPLETE"

    unclassified_indices = class_indices[SESSION_CLASS_UNCLASSIFIED_EXTENDED]
    if not unclassified_indices:
        unclassified_coverage = "NOT_APPLICABLE"
    elif outside_session or any(idx not in ambiguous_indices for idx in unclassified_indices):
        unclassified_coverage = "REJECTED"
    else:
        unclassified_coverage = "NOT_ASSESSED"

    continuous_report = _build_class_report(
        SESSION_CLASS_CONTINUOUS,
        indices=class_indices[SESSION_CLASS_CONTINUOUS],
        rejected_indices=rejected_indices,
        zero_volume_count=class_zero_volume[SESSION_CLASS_CONTINUOUS],
        ohlc_error_count=class_ohlc_errors[SESSION_CLASS_CONTINUOUS],
        timestamps=class_timestamps[SESSION_CLASS_CONTINUOUS],
        duplicate_timestamps=class_duplicates[SESSION_CLASS_CONTINUOUS],
        off_grid_timestamps=class_off_grid[SESSION_CLASS_CONTINUOUS],
        observed_dates=sorted(d.isoformat() for d in continuous_valid_slots_by_date),
        expected_missing_intervals=continuous_missing_intervals,
        coverage_status=continuous_coverage,
    )
    closing_auction_report = _build_class_report(
        SESSION_CLASS_CLOSING_AUCTION,
        indices=class_indices[SESSION_CLASS_CLOSING_AUCTION],
        rejected_indices=rejected_indices,
        zero_volume_count=class_zero_volume[SESSION_CLASS_CLOSING_AUCTION],
        ohlc_error_count=class_ohlc_errors[SESSION_CLASS_CLOSING_AUCTION],
        timestamps=class_timestamps[SESSION_CLASS_CLOSING_AUCTION],
        duplicate_timestamps=class_duplicates[SESSION_CLASS_CLOSING_AUCTION],
        off_grid_timestamps=class_off_grid[SESSION_CLASS_CLOSING_AUCTION],
        observed_dates=sorted(d.isoformat() for d in cas_valid_slots_by_date),
        expected_missing_intervals=cas_missing_intervals,
        coverage_status=cas_coverage,
    )
    unclassified_report = _build_class_report(
        SESSION_CLASS_UNCLASSIFIED_EXTENDED,
        indices=unclassified_indices,
        rejected_indices=rejected_indices,
        zero_volume_count=class_zero_volume[SESSION_CLASS_UNCLASSIFIED_EXTENDED],
        ohlc_error_count=class_ohlc_errors[SESSION_CLASS_UNCLASSIFIED_EXTENDED],
        timestamps=class_timestamps[SESSION_CLASS_UNCLASSIFIED_EXTENDED],
        duplicate_timestamps=class_duplicates[SESSION_CLASS_UNCLASSIFIED_EXTENDED],
        off_grid_timestamps=class_off_grid[SESSION_CLASS_UNCLASSIFIED_EXTENDED],
        observed_dates=sorted(unclassified_dates),
        expected_missing_intervals=(),
        coverage_status=unclassified_coverage,
    )

    ordered_schedules = [schedules_by_date[d] for d in sorted(schedules_by_date)]
    sched_ids, sched_sources = _unique_schedule_metadata(ordered_schedules)
    observed_dates = tuple(sorted(d.isoformat() for d in continuous_valid_slots_by_date))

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
        expected_missing_intervals=tuple(continuous_missing_intervals),
        issues=tuple(issues),
        session_classification_version=SESSION_CLASSIFICATION_VERSION,
        session_schedule_ids=sched_ids,
        session_schedule_sources=sched_sources,
        cas_eligible=cas_eligible,
        cas_eligible_status=eff_cas_status,
        cas_eligible_as_of_date=as_of_str,
        historical_cas_eligibility_status=hist_status,
        continuous_session=continuous_report,
        closing_auction_session=closing_auction_report,
        unclassified_extended_session=unclassified_report,
        closing_auction_missing_intervals=tuple(cas_missing_intervals),
        ambiguous_cas_window_timestamps=tuple(ambiguous_cas_window),
    )
