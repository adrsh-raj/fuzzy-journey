"""Auditable Phase 1 validation for 5-minute NSE cash-equity OHLCV candles.

Never auto-fills missing bars and never silently discards corrupt records.
Weekends and explicitly configured exchange holidays are excluded from
intraday gap reporting.
"""

from __future__ import annotations

import itertools
import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from fuzzy_journey.data.models import CandleRecord

DEFAULT_EXCHANGE_TIMEZONE = "Asia/Kolkata"
DEFAULT_SESSION_START = time(9, 15)
# Last 5-minute bar in the 09:15-15:30 IST regular session starts at 15:25.
DEFAULT_SESSION_END = time(15, 25)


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
    trading_date: date, *, start: time, end: time, step_min: int
) -> list[datetime]:
    tz = ZoneInfo(DEFAULT_EXCHANGE_TIMEZONE)
    current = datetime.combine(trading_date, start, tzinfo=tz)
    stop = datetime.combine(trading_date, end, tzinfo=tz)
    step = timedelta(minutes=step_min)
    slots: list[datetime] = []
    while current <= stop:
        slots.append(current)
        current += step
    return slots


def validate_candles(
    candles: Sequence[CandleRecord],
    *,
    expected_timezone: str = DEFAULT_EXCHANGE_TIMEZONE,
    interval_minutes: int = 5,
    session_start: time = DEFAULT_SESSION_START,
    session_end: time = DEFAULT_SESSION_END,
    holidays: frozenset[date] = frozenset(),
    require_chronological: bool = True,
    sorted_for_validation: bool = False,
) -> ValidationReport:
    """Validate OHLCV candles against Phase 1 data-quality invariants."""
    tz = ZoneInfo(expected_timezone)
    expected_offset = datetime(2025, 1, 2, 9, 15, tzinfo=tz).utcoffset()

    issues: list[ValidationIssue] = []
    rejected_indices: set[int] = set()
    parsed_timestamps: list[datetime] = []
    off_grid: list[str] = []
    outside_session: list[str] = []
    valid_session_slots_by_date: dict[date, set[datetime]] = {}

    for index, candle in enumerate(candles):
        row_has_error = False
        ts_str: str | None = None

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
        if candle.timestamp.tzinfo is None or candle.timestamp.utcoffset() is None:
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
        elif candle.timestamp.utcoffset() != expected_offset:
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

        localized = candle.timestamp.astimezone(tz) if candle.timestamp.tzinfo is not None else None
        if localized is not None:
            parsed_timestamps.append(localized)
            if (
                localized.minute % interval_minutes != 0
                or localized.second != 0
                or localized.microsecond != 0
            ):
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

            bar_time = localized.timetz().replace(tzinfo=None)
            if bar_time < session_start or bar_time > session_end:
                outside_session.append(ts_str)
                issues.append(
                    ValidationIssue(
                        "warning",
                        "OUTSIDE_REGULAR_SESSION",
                        index,
                        ts_str,
                        "Timestamp falls outside regular NSE equity session.",
                    )
                )
            elif (
                localized.weekday() < 5
                and localized.date() not in holidays
                and localized.minute % interval_minutes == 0
                and localized.second == 0
                and localized.microsecond == 0
            ):
                valid_session_slots_by_date.setdefault(localized.date(), set()).add(localized)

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

    counts = Counter(ts.isoformat() for ts in parsed_timestamps)
    duplicates = tuple(sorted(ts for ts, count in counts.items() if count > 1))
    if duplicates:
        for dup in duplicates:
            issues.append(
                ValidationIssue(
                    "error",
                    "DUPLICATE_TIMESTAMP",
                    None,
                    dup,
                    "Duplicate candle timestamp detected.",
                )
            )

    missing_intervals: list[str] = []
    for trading_date in sorted(valid_session_slots_by_date):
        observed = valid_session_slots_by_date[trading_date]
        for slot in _expected_session_slots(
            trading_date,
            start=session_start,
            end=session_end,
            step_min=interval_minutes,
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
        duplicate_timestamps=duplicates,
        off_grid_timestamps=tuple(off_grid),
        outside_session_timestamps=tuple(outside_session),
        expected_missing_intervals=tuple(missing_intervals),
        issues=tuple(issues),
    )
