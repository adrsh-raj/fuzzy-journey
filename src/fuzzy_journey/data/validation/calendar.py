"""Versioned, provenance-backed NSE Capital Market trading calendar snapshots.

Replaces holiday-only lists with explicit day-type semantics (regular sessions,
holidays, special sessions, Muhurat sessions with optional CAS vs non-CAS split,
shortened sessions, exceptional closures, timing changes, and pending sessions).

Fail-closed invariants:
- ``calendar_complete=True`` requires at least one verified source with URL,
  circular reference, publication date, UTC retrieval timestamp, and SHA-256
  checksum, plus zero ``pending_session`` entries and zero unverified rules.
- Pending special-session dates (such as 2027-10-29 Diwali Laxmi Pujan before
  NSE notifies Muhurat timings) are never treated as regular trading sessions.
- Weekends are closed unless an explicit verified special/Muhurat/shortened/
  timing-change rule exists for that date.
- Backward-compatible conversion to :class:`ExchangeCalendar` is provided via
  :meth:`TradingCalendarSnapshot.to_exchange_calendar`.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from zoneinfo import ZoneInfo

from fuzzy_journey.data.validation.candles import DEFAULT_EXCHANGE_TIMEZONE, ExchangeCalendar
from fuzzy_journey.data.validation.schedules import (
    CAS_INITIAL_EFFECTIVE_DATE,
    SESSION_CLASSIFICATION_VERSION,
    SessionSchedule,
    resolve_session_schedule,
)

CALENDAR_SCHEMA_VERSION = "1.0"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_OPEN_DAY_TYPES = frozenset(
    {
        "regular_trading_day",
        "special_session",
        "muhurat_session",
        "shortened_session",
        "timing_change",
    }
)
_CLOSED_DAY_TYPES = frozenset(
    {
        "exchange_holiday",
        "exceptional_closure",
        "pending_session",
    }
)


class CalendarError(ValueError):
    """Raised when a versioned trading calendar snapshot is invalid or incomplete."""


class CalendarDayType(StrEnum):
    """Explicit day classification in a versioned NSE trading calendar."""

    REGULAR_TRADING_DAY = "regular_trading_day"
    EXCHANGE_HOLIDAY = "exchange_holiday"
    SPECIAL_SESSION = "special_session"
    MUHURAT_SESSION = "muhurat_session"
    SHORTENED_SESSION = "shortened_session"
    EXCEPTIONAL_CLOSURE = "exceptional_closure"
    TIMING_CHANGE = "timing_change"
    PENDING_SESSION = "pending_session"


def _parse_date_strict(raw: object, name: str) -> date:
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        raise CalendarError(f"{name} must be a YYYY-MM-DD date string.")
    try:
        return date.fromisoformat(raw.strip())
    except ValueError as exc:
        raise CalendarError(f"{name} has invalid ISO date {raw!r}.") from exc


def _parse_optional_date(raw: object, name: str) -> date | None:
    if raw is None:
        return None
    return _parse_date_strict(raw, name)


def _parse_optional_time(raw: object, name: str) -> time | None:
    if raw is None:
        return None
    if isinstance(raw, time):
        parsed = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            parsed = time.fromisoformat(raw.strip())
        except ValueError as exc:
            raise CalendarError(f"{name} has invalid ISO time {raw!r}.") from exc
    else:
        raise CalendarError(f"{name} must be HH:MM or HH:MM:SS time string or null.")
    if parsed.tzinfo is not None:
        raise CalendarError(f"{name} must be a naive {DEFAULT_EXCHANGE_TIMEZONE} local time.")
    return parsed


def _require_5m_grid(value: time, name: str) -> None:
    if value.minute % 5 != 0 or value.second != 0 or value.microsecond != 0:
        raise CalendarError(f"{name} ({value.isoformat()}) must align to the 5-minute grid.")


def _validate_utc_iso(raw: str, name: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        raise CalendarError(f"{name} must not be empty.")
    normalized = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise CalendarError(f"{name} is invalid ISO 8601: {raw!r}.") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise CalendarError(f"{name} must be timezone-aware UTC (+00:00).")
    return parsed.isoformat()


def _validate_pair(
    start: time | None,
    end: time | None,
    *,
    label: str,
    require_grid: bool = True,
) -> None:
    if (start is None) != (end is None):
        raise CalendarError(f"{label} requires both start and end times (or both null).")
    if start is not None and end is not None:
        if end < start:
            raise CalendarError(f"{label} end ({end.isoformat()}) precedes start.")
        if require_grid:
            _require_5m_grid(start, f"{label}_start")
            _require_5m_grid(end, f"{label}_end")


@dataclass(frozen=True)
class CalendarSourceRef:
    """Traceable primary-source reference for a calendar snapshot."""

    source_id: str
    source_url: str
    title: str
    circular_ref: str
    published_on: date
    retrieved_at_utc: str
    covered_from: date
    covered_to: date
    exchange_segment: str
    timezone: str = DEFAULT_EXCHANGE_TIMEZONE
    sha256: str | None = None
    review_status: str = "verified"  # "verified" | "pending_review" | "unavailable"
    notes: str = ""

    def __post_init__(self) -> None:
        for fname in ("source_id", "source_url", "title", "circular_ref", "exchange_segment"):
            val = getattr(self, fname)
            if not isinstance(val, str) or not val.strip():
                raise CalendarError(f"CalendarSourceRef.{fname} must be a non-empty string.")
        if self.timezone != DEFAULT_EXCHANGE_TIMEZONE:
            raise CalendarError(
                f"CalendarSourceRef.timezone must be {DEFAULT_EXCHANGE_TIMEZONE!r} "
                f"(got {self.timezone!r})."
            )
        if self.covered_to < self.covered_from:
            raise CalendarError("CalendarSourceRef.covered_to precedes covered_from.")
        norm_utc = _validate_utc_iso(self.retrieved_at_utc, "CalendarSourceRef.retrieved_at_utc")
        object.__setattr__(self, "retrieved_at_utc", norm_utc)
        if self.sha256 is not None and _SHA256_RE.fullmatch(self.sha256) is None:
            raise CalendarError(
                "CalendarSourceRef.sha256 must be a 64-character lowercase hex digest or None."
            )

    def to_dict(self) -> dict[str, object]:
        """Serialize to a deterministic JSON-compatible dictionary."""
        return {
            "source_id": self.source_id,
            "source_url": self.source_url,
            "title": self.title,
            "circular_ref": self.circular_ref,
            "published_on": self.published_on.isoformat(),
            "retrieved_at_utc": self.retrieved_at_utc,
            "covered_from": self.covered_from.isoformat(),
            "covered_to": self.covered_to.isoformat(),
            "exchange_segment": self.exchange_segment,
            "timezone": self.timezone,
            "sha256": self.sha256,
            "review_status": self.review_status,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class CalendarDayRule:
    """Explicit session rule for one exchange-local date in ``Asia/Kolkata``.

    All ``continuous_*`` and ``closing_auction_*`` times follow the repository's
    5-minute bar-start convention in IST (e.g., wall-clock ``14:20-15:15`` uses
    bar-starts ``14:20..15:10``). Optional ``cas_continuous_*`` captures sessions
    like Diwali Muhurat 2026 (``NSE/CMTR/76941``) where CAS and non-CAS stocks
    have different continuous close times.
    """

    trading_date: date
    day_type: str
    reason: str
    source_refs: tuple[str, ...] = ()
    pre_open_start: time | None = None
    pre_open_end: time | None = None
    continuous_start: time | None = None
    continuous_end: time | None = None
    cas_continuous_start: time | None = None
    cas_continuous_end: time | None = None
    closing_auction_start: time | None = None
    closing_auction_end: time | None = None
    closing_auction_wall_window: str | None = None
    expected_schedule_id: str | None = None
    is_verified: bool = True
    notes: str = ""
    extra_continuous_windows: tuple[tuple[time, time], ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.trading_date, date) or isinstance(self.trading_date, datetime):
            raise CalendarError("CalendarDayRule.trading_date must be a date-only object.")
        valid_types = {member.value for member in CalendarDayType}
        if self.day_type not in valid_types:
            raise CalendarError(
                f"Unsupported CalendarDayRule.day_type {self.day_type!r}; "
                f"expected one of {sorted(valid_types)}."
            )
        if not isinstance(self.is_verified, bool):
            raise CalendarError("CalendarDayRule.is_verified must be an actual bool.")
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise CalendarError("CalendarDayRule.reason must be a non-empty string.")
        _validate_pair(
            self.pre_open_start,
            self.pre_open_end,
            label="pre_open",
            require_grid=False,
        )
        _validate_pair(self.continuous_start, self.continuous_end, label="continuous")
        _validate_pair(self.cas_continuous_start, self.cas_continuous_end, label="cas_continuous")
        _validate_pair(
            self.closing_auction_start,
            self.closing_auction_end,
            label="closing_auction",
        )
        frozen_extra: list[tuple[time, time]] = []
        for idx, win in enumerate(self.extra_continuous_windows):
            if (
                isinstance(win, (str, bytes, bytearray))
                or not isinstance(win, Sequence)
                or len(win) != 2
            ):
                raise CalendarError(
                    f"extra_continuous_windows[{idx}] must be a (start, end) time pair."
                )
            w_start, w_end = win
            if not isinstance(w_start, time) or not isinstance(w_end, time):
                raise CalendarError(
                    f"extra_continuous_windows[{idx}] bounds must be datetime.time values."
                )
            if w_start.tzinfo is not None or w_end.tzinfo is not None:
                raise CalendarError(
                    f"extra_continuous_windows[{idx}] times must be naive "
                    f"{DEFAULT_EXCHANGE_TIMEZONE} local times."
                )
            _validate_pair(w_start, w_end, label=f"extra_continuous_windows[{idx}]")
            frozen_extra.append((w_start, w_end))
        frozen_extra.sort(key=lambda pair: (pair[0], pair[1]))
        if self.day_type in _CLOSED_DAY_TYPES and any(
            t is not None
            for t in (
                self.continuous_start,
                self.cas_continuous_start,
                self.closing_auction_start,
            )
        ):
            raise CalendarError(
                f"Closed/pending day_type {self.day_type!r} on {self.trading_date.isoformat()} "
                "cannot declare live continuous or closing-auction session bounds."
            )
        if self.day_type in _CLOSED_DAY_TYPES and frozen_extra:
            raise CalendarError(
                f"Closed/pending day_type {self.day_type!r} on {self.trading_date.isoformat()} "
                "cannot declare extra_continuous_windows."
            )
        if self.day_type in _OPEN_DAY_TYPES and self.continuous_start is None:
            raise CalendarError(
                f"Open day_type {self.day_type!r} on {self.trading_date.isoformat()} "
                "requires continuous_start and continuous_end bar-start times."
            )
        if self.continuous_start is not None and self.continuous_end is not None and frozen_extra:
            all_wins = sorted(
                [(self.continuous_start, self.continuous_end), *frozen_extra],
                key=lambda pair: (pair[0], pair[1]),
            )
            for (_, prev_end), (next_start, _) in itertools.pairwise(all_wins):
                if next_start <= prev_end:
                    raise CalendarError(
                        f"Overlapping continuous windows on {self.trading_date.isoformat()}."
                    )
        object.__setattr__(self, "extra_continuous_windows", tuple(frozen_extra))
        object.__setattr__(self, "source_refs", tuple(self.source_refs))

    @property
    def is_trading_day(self) -> bool:
        return self.day_type in _OPEN_DAY_TYPES

    def to_dict(self) -> dict[str, object]:
        """Serialize to a deterministic JSON-compatible dictionary."""
        return {
            "trading_date": self.trading_date.isoformat(),
            "day_type": self.day_type,
            "reason": self.reason,
            "source_refs": list(self.source_refs),
            "pre_open_start": self.pre_open_start.isoformat() if self.pre_open_start else None,
            "pre_open_end": self.pre_open_end.isoformat() if self.pre_open_end else None,
            "continuous_start": (
                self.continuous_start.isoformat() if self.continuous_start else None
            ),
            "continuous_end": self.continuous_end.isoformat() if self.continuous_end else None,
            "cas_continuous_start": (
                self.cas_continuous_start.isoformat() if self.cas_continuous_start else None
            ),
            "cas_continuous_end": (
                self.cas_continuous_end.isoformat() if self.cas_continuous_end else None
            ),
            "closing_auction_start": (
                self.closing_auction_start.isoformat() if self.closing_auction_start else None
            ),
            "closing_auction_end": (
                self.closing_auction_end.isoformat() if self.closing_auction_end else None
            ),
            "closing_auction_wall_window": self.closing_auction_wall_window,
            "expected_schedule_id": self.expected_schedule_id,
            "is_verified": self.is_verified,
            "notes": self.notes,
            "extra_continuous_windows": [
                [w_start.isoformat(), w_end.isoformat()]
                for w_start, w_end in self.extra_continuous_windows
            ],
        }


@dataclass(frozen=True)
class ScheduleWindowRef:
    """Effective date window linking a calendar snapshot to a session schedule ID."""

    schedule_id: str
    version: str
    effective_from: date
    effective_to: date | None
    source_refs: tuple[str, ...] = ()
    notes: str = ""
    continuous_start: time | None = None
    continuous_end: time | None = None
    cas_continuous_start: time | None = None
    cas_continuous_end: time | None = None
    closing_auction_start: time | None = None
    closing_auction_end: time | None = None
    closing_auction_wall_window: str | None = None
    is_verified: bool = True

    def __post_init__(self) -> None:
        if not self.schedule_id.strip() or not self.version.strip():
            raise CalendarError("ScheduleWindowRef requires non-empty schedule_id and version.")
        if self.effective_to is not None and self.effective_to < self.effective_from:
            raise CalendarError("ScheduleWindowRef.effective_to precedes effective_from.")
        if not isinstance(self.is_verified, bool):
            raise CalendarError("ScheduleWindowRef.is_verified must be a bool.")
        _validate_pair(
            self.continuous_start, self.continuous_end, label="schedule_window_continuous"
        )
        _validate_pair(
            self.cas_continuous_start,
            self.cas_continuous_end,
            label="schedule_window_cas_continuous",
        )
        _validate_pair(
            self.closing_auction_start,
            self.closing_auction_end,
            label="schedule_window_closing_auction",
        )
        object.__setattr__(self, "source_refs", tuple(self.source_refs))
        if len(set(self.source_refs)) != len(self.source_refs):
            raise CalendarError("ScheduleWindowRef.source_refs contains duplicate source IDs.")

    def to_dict(self) -> dict[str, object]:
        """Serialize to a deterministic JSON-compatible dictionary."""
        return {
            "schedule_id": self.schedule_id,
            "version": self.version,
            "effective_from": self.effective_from.isoformat(),
            "effective_to": self.effective_to.isoformat() if self.effective_to else None,
            "source_refs": list(self.source_refs),
            "notes": self.notes,
            "continuous_start": (
                self.continuous_start.isoformat() if self.continuous_start else None
            ),
            "continuous_end": (self.continuous_end.isoformat() if self.continuous_end else None),
            "cas_continuous_start": (
                self.cas_continuous_start.isoformat() if self.cas_continuous_start else None
            ),
            "cas_continuous_end": (
                self.cas_continuous_end.isoformat() if self.cas_continuous_end else None
            ),
            "closing_auction_start": (
                self.closing_auction_start.isoformat() if self.closing_auction_start else None
            ),
            "closing_auction_end": (
                self.closing_auction_end.isoformat() if self.closing_auction_end else None
            ),
            "closing_auction_wall_window": self.closing_auction_wall_window,
            "is_verified": self.is_verified,
        }


@dataclass(frozen=True)
class ResolvedCalendarDay:
    """Resolved session classification, schedule, and expected 5m bar-start slots."""

    trading_date: date
    day_type: str
    is_trading_day: bool
    is_verified: bool
    reason: str
    schedule: SessionSchedule | None
    eligibility_status: str
    continuous_slots_ist: tuple[datetime, ...]
    closing_auction_slots_ist: tuple[datetime, ...]
    source_refs: tuple[str, ...]


def _enumerate_slots(
    trading_date: date,
    start: time | None,
    end: time | None,
    tz: ZoneInfo,
) -> tuple[datetime, ...]:
    if start is None or end is None:
        return ()
    current = datetime.combine(trading_date, start, tzinfo=tz)
    stop = datetime.combine(trading_date, end, tzinfo=tz)
    slots: list[datetime] = []
    while current <= stop:
        slots.append(current)
        current += timedelta(minutes=5)
    return tuple(slots)


@dataclass(frozen=True)
class TradingCalendarSnapshot:
    """Immutable, versioned, provenance-backed NSE trading calendar snapshot."""

    exchange: str
    segment: str
    calendar_version: str
    snapshot_id: str
    coverage_start: date
    coverage_end: date
    timezone: str
    sources: tuple[CalendarSourceRef, ...]
    day_rules: Mapping[date, CalendarDayRule] = field(default_factory=lambda: MappingProxyType({}))
    schedule_windows: tuple[ScheduleWindowRef, ...] = ()
    weekend_holidays: tuple[tuple[date, str], ...] = ()
    pending_dates: frozenset[date] = frozenset()
    calendar_complete: bool = False
    review_status: str = "partial"  # "verified_complete" | "partial" | "pending_review"
    supersedes_version: str | None = None
    change_record: str = ""
    schema_version: str = CALENDAR_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.exchange != "NSE":
            raise CalendarError(f"TradingCalendarSnapshot.exchange must be 'NSE' ({self.exchange})")
        if self.segment not in {"NSE_EQ", "Capital Market"}:
            raise CalendarError(
                f"TradingCalendarSnapshot.segment must be 'NSE_EQ' or 'Capital Market' "
                f"(got {self.segment!r})."
            )
        if self.timezone != DEFAULT_EXCHANGE_TIMEZONE:
            raise CalendarError(
                f"TradingCalendarSnapshot.timezone must be {DEFAULT_EXCHANGE_TIMEZONE!r}."
            )
        if not self.calendar_version.strip() or not self.snapshot_id.strip():
            raise CalendarError("calendar_version and snapshot_id must be non-empty.")
        if self.coverage_end < self.coverage_start:
            raise CalendarError("coverage_end precedes coverage_start.")
        if not isinstance(self.calendar_complete, bool):
            raise CalendarError("calendar_complete must be an actual bool.")

        sources_tuple = tuple(self.sources)
        known_source_ids = {s.source_id for s in sources_tuple}
        object.__setattr__(self, "sources", sources_tuple)
        object.__setattr__(self, "schedule_windows", tuple(self.schedule_windows))
        object.__setattr__(self, "weekend_holidays", tuple(self.weekend_holidays))
        object.__setattr__(self, "pending_dates", frozenset(self.pending_dates))

        copied_windows = tuple(self.schedule_windows)
        for window in copied_windows:
            if not isinstance(window, ScheduleWindowRef):
                raise CalendarError("schedule_windows must contain ScheduleWindowRef instances.")
            if window.effective_from < self.coverage_start or (
                window.effective_to is not None and window.effective_to > self.coverage_end
            ):
                raise CalendarError(
                    f"Schedule window {window.schedule_id!r} lies outside calendar coverage."
                )
            for ref in window.source_refs:
                if ref not in known_source_ids:
                    raise CalendarError(
                        f"Schedule window {window.schedule_id!r} references unknown "
                        f"source_id {ref!r}."
                    )
        ordered_windows = sorted(copied_windows, key=lambda w: w.effective_from)
        previous_end: date | None = None
        for window in ordered_windows:
            if previous_end is not None and window.effective_from <= previous_end:
                raise CalendarError(
                    f"Schedule window overlap at {window.schedule_id!r} "
                    f"({window.effective_from.isoformat()})."
                )
            previous_end = window.effective_to or self.coverage_end
        object.__setattr__(self, "schedule_windows", copied_windows)

        copied_rules: dict[date, CalendarDayRule] = {}
        for day, rule in self.day_rules.items():
            if not isinstance(day, date) or isinstance(day, datetime):
                raise CalendarError("day_rules keys must be date-only objects.")
            if not isinstance(rule, CalendarDayRule):
                raise CalendarError("day_rules values must be CalendarDayRule instances.")
            if rule.trading_date != day:
                raise CalendarError(
                    f"day_rules key {day.isoformat()} does not match rule.trading_date."
                )
            if not (self.coverage_start <= day <= self.coverage_end):
                raise CalendarError(
                    f"day_rules date {day.isoformat()} lies outside coverage "
                    f"[{self.coverage_start.isoformat()}, {self.coverage_end.isoformat()}]."
                )
            for ref in rule.source_refs:
                if ref not in known_source_ids:
                    raise CalendarError(
                        f"day_rules[{day.isoformat()}] references unknown source_id {ref!r}."
                    )
            if self.calendar_complete and not rule.source_refs:
                raise CalendarError(
                    f"calendar_complete=True requires source references for "
                    f"day rule {day.isoformat()}."
                )
            copied_rules[day] = rule
        object.__setattr__(self, "day_rules", MappingProxyType(copied_rules))

        for pending in self.pending_dates:
            if not (self.coverage_start <= pending <= self.coverage_end):
                raise CalendarError(
                    f"pending_date {pending.isoformat()} lies outside coverage range."
                )

        if self.calendar_complete:
            if not sources_tuple:
                raise CalendarError("calendar_complete=True requires at least one source.")
            for src in sources_tuple:
                if src.sha256 is None or src.review_status != "verified":
                    raise CalendarError(
                        f"calendar_complete=True requires verified source snapshots with SHA-256 "
                        f"(source {src.source_id!r} has sha256={src.sha256!r}, "
                        f"review_status={src.review_status!r})."
                    )
            if self.pending_dates:
                pending_list = ", ".join(sorted(d.isoformat() for d in self.pending_dates))
                raise CalendarError(
                    "calendar_complete=True is forbidden while pending_dates exist: "
                    f"{pending_list}."
                )
            for day, rule in copied_rules.items():
                if rule.day_type == CalendarDayType.PENDING_SESSION.value:
                    raise CalendarError(
                        "calendar_complete=True is forbidden with pending_session on "
                        f"{day.isoformat()}."
                    )
                if not rule.is_verified:
                    raise CalendarError(
                        "calendar_complete=True is forbidden with unverified rule on "
                        f"{day.isoformat()}."
                    )

            # A complete calendar needs evidence covering every claimed date, not
            # merely one verified source somewhere inside the interval.
            coverage_intervals = sorted(
                (
                    max(src.covered_from, self.coverage_start),
                    min(src.covered_to, self.coverage_end),
                )
                for src in sources_tuple
                if src.review_status == "verified"
                and src.sha256 is not None
                and src.covered_to >= self.coverage_start
                and src.covered_from <= self.coverage_end
                and src.exchange_segment in {self.segment, "Capital Market", "NSE_EQ"}
            )
            cursor = self.coverage_start
            for interval_start, interval_end in coverage_intervals:
                if interval_end < cursor:
                    continue
                if interval_start > cursor:
                    raise CalendarError(
                        f"Verified source coverage gap at {cursor.isoformat()} "
                        f"before {interval_start.isoformat()}."
                    )
                cursor = max(cursor, interval_end + timedelta(days=1))
                if cursor > self.coverage_end:
                    break
            if cursor <= self.coverage_end:
                raise CalendarError(
                    f"Verified source coverage does not reach {self.coverage_end.isoformat()}."
                )

            # Schedule windows must form a contiguous, non-overlapping partition
            # of the full claimed range. Special day rules still override the window.
            if not ordered_windows:
                raise CalendarError(
                    "calendar_complete=True requires schedule windows covering the full range."
                )
            schedule_cursor = self.coverage_start
            for window in ordered_windows:
                if window.effective_from > schedule_cursor:
                    raise CalendarError(
                        f"Schedule window coverage gap at {schedule_cursor.isoformat()}."
                    )
                if window.effective_from < schedule_cursor:
                    raise CalendarError(f"Schedule window overlap at {window.schedule_id!r}.")
                if not window.source_refs:
                    raise CalendarError(
                        f"Schedule window {window.schedule_id!r} requires source references."
                    )
                if window.continuous_start is None or window.continuous_end is None:
                    raise CalendarError(
                        f"Schedule window {window.schedule_id!r} requires explicit "
                        "continuous bounds."
                    )
                window_end = window.effective_to or self.coverage_end
                verified_window_sources = [
                    src
                    for src in sources_tuple
                    if src.source_id in window.source_refs
                    and src.review_status == "verified"
                    and src.sha256 is not None
                    and src.covered_from <= window.effective_from
                    and src.covered_to >= window_end
                    and src.exchange_segment in {self.segment, "Capital Market", "NSE_EQ"}
                ]
                if window.is_verified and not verified_window_sources:
                    raise CalendarError(
                        f"Schedule window {window.schedule_id!r} lacks full-period "
                        "verified source coverage."
                    )
                if not window.is_verified:
                    raise CalendarError(
                        "calendar_complete=True is forbidden with unverified schedule "
                        f"{window.schedule_id!r}."
                    )
                schedule_cursor = window_end + timedelta(days=1)
            if schedule_cursor <= self.coverage_end:
                raise CalendarError(
                    f"Schedule windows do not cover through {self.coverage_end.isoformat()}."
                )

            if self.pending_dates:
                pending_list = ", ".join(sorted(d.isoformat() for d in self.pending_dates))
                raise CalendarError(
                    f"calendar_complete=True is forbidden while pending_dates exist: "
                    f"{pending_list}."
                )
            for day, rule in copied_rules.items():
                if rule.day_type == CalendarDayType.PENDING_SESSION.value:
                    raise CalendarError(
                        f"calendar_complete=True is forbidden with pending_session on "
                        f"{day.isoformat()}."
                    )
                if not rule.is_verified:
                    raise CalendarError(
                        f"calendar_complete=True is forbidden with unverified rule on "
                        f"{day.isoformat()}."
                    )

    def is_complete_for_range(self, start: date, end: date) -> tuple[bool, str]:
        """Check whether this snapshot authoritatively covers ``[start, end]``."""
        if end < start:
            return False, "INVALID_RANGE"
        if start < self.coverage_start or end > self.coverage_end:
            return (
                False,
                f"OUTSIDE_CALENDAR_COVERAGE({self.coverage_start.isoformat()}.."
                f"{self.coverage_end.isoformat()})",
            )
        pending_in_range = sorted(d.isoformat() for d in self.pending_dates if start <= d <= end)
        if pending_in_range:
            return False, f"PENDING_SESSION_DATES({','.join(pending_in_range)})"
        pending_rules = sorted(
            d.isoformat()
            for d, rule in self.day_rules.items()
            if start <= d <= end
            and (rule.day_type == CalendarDayType.PENDING_SESSION.value or not rule.is_verified)
        )
        if pending_rules:
            return False, f"UNVERIFIED_OR_PENDING_RULES({','.join(pending_rules)})"
        if not self.calendar_complete:
            return False, f"CALENDAR_SNAPSHOT_INCOMPLETE({self.calendar_version})"
        return True, "VERIFIED_COMPLETE"

    def resolve_day(
        self,
        trading_date: date,
        *,
        cas_eligible: bool | None = None,
        cas_eligible_as_of_date: date | None = None,
        historical_cas_eligibility_confirmed: bool = False,
    ) -> ResolvedCalendarDay:
        """Resolve day type, schedule, and expected IST 5m bar-start slots."""
        tz = ZoneInfo(DEFAULT_EXCHANGE_TIMEZONE)
        if not (self.coverage_start <= trading_date <= self.coverage_end):
            return ResolvedCalendarDay(
                trading_date=trading_date,
                day_type=CalendarDayType.PENDING_SESSION.value,
                is_trading_day=False,
                is_verified=False,
                reason="Date outside calendar snapshot coverage.",
                schedule=None,
                eligibility_status="NOT_ASSESSED",
                continuous_slots_ist=(),
                closing_auction_slots_ist=(),
                source_refs=(),
            )

        rule = self.day_rules.get(trading_date)
        if rule is not None:
            if not rule.is_trading_day:
                return ResolvedCalendarDay(
                    trading_date=trading_date,
                    day_type=rule.day_type,
                    is_trading_day=False,
                    is_verified=rule.is_verified,
                    reason=rule.reason,
                    schedule=None,
                    eligibility_status=(
                        "NOT_APPLICABLE"
                        if trading_date < CAS_INITIAL_EFFECTIVE_DATE
                        else "NOT_ASSESSED"
                    ),
                    continuous_slots_ist=(),
                    closing_auction_slots_ist=(),
                    source_refs=rule.source_refs,
                )

            if rule.continuous_start is None or rule.continuous_end is None:
                raise CalendarError(
                    f"Open rule on {trading_date.isoformat()} missing continuous bounds."
                )
            cont_start = rule.continuous_start
            cont_end = rule.continuous_end
            cas_start = rule.closing_auction_start
            cas_end = rule.closing_auction_end
            elig_status: str

            if trading_date < CAS_INITIAL_EFFECTIVE_DATE:
                elig_status = "NOT_APPLICABLE"
                cas_start = None
                cas_end = None
            elif rule.cas_continuous_start is not None and rule.cas_continuous_end is not None:
                date_confirmed = cas_eligible is not None and (
                    historical_cas_eligibility_confirmed
                    or (
                        cas_eligible_as_of_date is not None
                        and cas_eligible_as_of_date == trading_date
                    )
                )
                if not date_confirmed:
                    # Conservative unconfirmed split: only the guaranteed-continuous overlap
                    # is emitted; differing CAS-window bars are not asserted.
                    cont_start = max(rule.continuous_start, rule.cas_continuous_start)
                    cont_end = min(rule.continuous_end, rule.cas_continuous_end)
                    cas_start = None
                    cas_end = None
                    elig_status = "NOT_ASSESSED"
                elif cas_eligible:
                    cont_start = rule.cas_continuous_start
                    cont_end = rule.cas_continuous_end
                    elig_status = "CONFIRMED_ELIGIBLE"
                else:
                    cas_start = None
                    cas_end = None
                    elig_status = "CONFIRMED_NOT_ELIGIBLE"
            else:
                date_confirmed = cas_eligible is not None and (
                    historical_cas_eligibility_confirmed
                    or (
                        cas_eligible_as_of_date is not None
                        and cas_eligible_as_of_date == trading_date
                    )
                )
                if not date_confirmed:
                    elig_status = "NOT_ASSESSED"
                else:
                    elig_status = "CONFIRMED_ELIGIBLE" if cas_eligible else "CONFIRMED_NOT_ELIGIBLE"

            schedule = SessionSchedule(
                schedule_id=rule.expected_schedule_id
                or f"calendar_{self.calendar_version}_{rule.day_type}",
                version=SESSION_CLASSIFICATION_VERSION,
                effective_from=trading_date,
                effective_to=trading_date,
                source="; ".join(rule.source_refs) or self.snapshot_id,
                cas_applicability=(
                    "pre_cas"
                    if trading_date < CAS_INITIAL_EFFECTIVE_DATE
                    else (
                        "cas_eligible"
                        if elig_status == "CONFIRMED_ELIGIBLE"
                        else (
                            "non_cas" if elig_status == "CONFIRMED_NOT_ELIGIBLE" else "unconfirmed"
                        )
                    )
                ),
                continuous_start=cont_start,
                continuous_end=cont_end,
                closing_auction_start=cas_start,
                closing_auction_end=cas_end,
                closing_auction_wall_window=(
                    rule.closing_auction_wall_window if cas_start is not None else None
                ),
            )
            primary_slots = _enumerate_slots(trading_date, cont_start, cont_end, tz)
            extra_slots: list[datetime] = []
            for w_start, w_end in rule.extra_continuous_windows:
                extra_slots.extend(_enumerate_slots(trading_date, w_start, w_end, tz))
            all_cont_slots = tuple(sorted((*primary_slots, *extra_slots)))
            return ResolvedCalendarDay(
                trading_date=trading_date,
                day_type=rule.day_type,
                is_trading_day=True,
                is_verified=rule.is_verified,
                reason=rule.reason,
                schedule=schedule,
                eligibility_status=elig_status,
                continuous_slots_ist=all_cont_slots,
                closing_auction_slots_ist=_enumerate_slots(trading_date, cas_start, cas_end, tz),
                source_refs=rule.source_refs,
            )

        if trading_date in self.pending_dates:
            return ResolvedCalendarDay(
                trading_date=trading_date,
                day_type=CalendarDayType.PENDING_SESSION.value,
                is_trading_day=False,
                is_verified=False,
                reason="Pending official exchange session timing notification.",
                schedule=None,
                eligibility_status="NOT_ASSESSED",
                continuous_slots_ist=(),
                closing_auction_slots_ist=(),
                source_refs=(),
            )

        if trading_date.weekday() >= 5:
            return ResolvedCalendarDay(
                trading_date=trading_date,
                day_type=CalendarDayType.EXCHANGE_HOLIDAY.value,
                is_trading_day=False,
                is_verified=self.calendar_complete,
                reason="Weekend (no sourced special session rule).",
                schedule=None,
                eligibility_status="NOT_APPLICABLE"
                if trading_date < CAS_INITIAL_EFFECTIVE_DATE
                else "NOT_ASSESSED",
                continuous_slots_ist=(),
                closing_auction_slots_ist=(),
                source_refs=(),
            )

        matching_windows = [
            window
            for window in self.schedule_windows
            if window.effective_from <= trading_date
            and (window.effective_to is None or trading_date <= window.effective_to)
        ]
        if len(matching_windows) > 1 or (self.calendar_complete and len(matching_windows) != 1):
            return ResolvedCalendarDay(
                trading_date=trading_date,
                day_type=CalendarDayType.PENDING_SESSION.value,
                is_trading_day=False,
                is_verified=False,
                reason="No unique verified schedule window covers this trading date.",
                schedule=None,
                eligibility_status="NOT_ASSESSED",
                continuous_slots_ist=(),
                closing_auction_slots_ist=(),
                source_refs=(),
            )

        if (
            not matching_windows
            or matching_windows[0].continuous_start is None
            or matching_windows[0].continuous_end is None
        ):
            # Legacy/partial snapshots may still be displayed for diagnostics, but
            # this fallback is never eligible for a COMPLETE calendar claim.
            resolved = resolve_session_schedule(
                trading_date,
                cas_eligible=cas_eligible,
                cas_eligible_as_of_date=cas_eligible_as_of_date,
                historical_cas_eligibility_confirmed=historical_cas_eligibility_confirmed,
            )
            return ResolvedCalendarDay(
                trading_date=trading_date,
                day_type=CalendarDayType.REGULAR_TRADING_DAY.value,
                is_trading_day=True,
                is_verified=False,
                reason="Fallback built-in session schedule; no explicit versioned window.",
                schedule=resolved.schedule,
                eligibility_status=resolved.eligibility_status,
                continuous_slots_ist=_enumerate_slots(
                    trading_date,
                    resolved.schedule.continuous_start,
                    resolved.schedule.continuous_end,
                    tz,
                ),
                closing_auction_slots_ist=_enumerate_slots(
                    trading_date,
                    resolved.schedule.closing_auction_start,
                    resolved.schedule.closing_auction_end,
                    tz,
                ),
                source_refs=tuple(s.source_id for s in self.sources),
            )

        window = matching_windows[0]
        window_continuous_start = window.continuous_start
        window_continuous_end = window.continuous_end
        if window_continuous_start is None or window_continuous_end is None:
            raise CalendarError(
                f"Schedule window {window.schedule_id!r} is missing continuous bounds."
            )
        cont_start = window_continuous_start
        cont_end = window_continuous_end
        window_cas_start: time | None = None
        window_cas_end: time | None = None
        cas_start = None
        cas_end = None
        cas_continuous_start = window.cas_continuous_start
        cas_continuous_end = window.cas_continuous_end
        eligibility_status: str
        cas_applicability: str

        if trading_date < CAS_INITIAL_EFFECTIVE_DATE:
            eligibility_status = "NOT_APPLICABLE"
            cas_applicability = "pre_cas"
        elif cas_continuous_start is not None and cas_continuous_end is not None:
            date_confirmed = cas_eligible is not None and (
                historical_cas_eligibility_confirmed
                or (cas_eligible_as_of_date is not None and cas_eligible_as_of_date == trading_date)
            )
            if not date_confirmed:
                cont_start = max(cont_start, cas_continuous_start)
                cont_end = min(cont_end, cas_continuous_end)
                eligibility_status = "NOT_ASSESSED"
                cas_applicability = "unconfirmed"
            elif cas_eligible:
                cont_start = cas_continuous_start
                cont_end = cas_continuous_end
                if (
                    window.closing_auction_start is not None
                    and window.closing_auction_end is not None
                ):
                    window_cas_start = window.closing_auction_start
                    window_cas_end = window.closing_auction_end
                    eligibility_status = "CONFIRMED_ELIGIBLE"
                    cas_applicability = "cas_eligible"
                else:
                    eligibility_status = "NOT_ASSESSED"
                    cas_applicability = "unconfirmed"
            else:
                eligibility_status = "CONFIRMED_NOT_ELIGIBLE"
                cas_applicability = "non_cas"
        else:
            date_confirmed = cas_eligible is not None and (
                historical_cas_eligibility_confirmed
                or (cas_eligible_as_of_date is not None and cas_eligible_as_of_date == trading_date)
            )
            if date_confirmed and not cas_eligible:
                eligibility_status = "CONFIRMED_NOT_ELIGIBLE"
                cas_applicability = "non_cas"
            else:
                eligibility_status = "NOT_ASSESSED"
                cas_applicability = "unconfirmed"

        schedule = SessionSchedule(
            schedule_id=window.schedule_id,
            version=window.version,
            effective_from=window.effective_from,
            effective_to=window.effective_to,
            source="; ".join(window.source_refs),
            cas_applicability=cas_applicability,
            continuous_start=cont_start,
            continuous_end=cont_end,
            closing_auction_start=window_cas_start,
            closing_auction_end=window_cas_end,
            closing_auction_wall_window=(
                window.closing_auction_wall_window if window_cas_start is not None else None
            ),
        )
        return ResolvedCalendarDay(
            trading_date=trading_date,
            day_type=CalendarDayType.REGULAR_TRADING_DAY.value,
            is_trading_day=True,
            is_verified=window.is_verified,
            reason="Regular session resolved from the effective versioned schedule window.",
            schedule=schedule,
            eligibility_status=eligibility_status,
            continuous_slots_ist=_enumerate_slots(trading_date, cont_start, cont_end, tz),
            closing_auction_slots_ist=_enumerate_slots(
                trading_date, window_cas_start, window_cas_end, tz
            ),
            source_refs=window.source_refs,
        )

    def to_exchange_calendar(self) -> ExchangeCalendar:
        """Convert to Phase 1/2 :class:`ExchangeCalendar` preserving fail-closed semantics."""
        holidays: set[date] = set(self.pending_dates)
        specials: dict[date, tuple[time, time]] = {}
        for day, rule in self.day_rules.items():
            if not rule.is_trading_day:
                holidays.add(day)
            elif (
                rule.day_type
                in {
                    CalendarDayType.SPECIAL_SESSION.value,
                    CalendarDayType.MUHURAT_SESSION.value,
                    CalendarDayType.SHORTENED_SESSION.value,
                    CalendarDayType.TIMING_CHANGE.value,
                }
                and rule.continuous_start is not None
                and rule.continuous_end is not None
            ):
                if rule.cas_continuous_start is not None and rule.cas_continuous_end is not None:
                    # Conservative shared continuous window for legacy tuple-only ExchangeCalendar.
                    specials[day] = (
                        max(rule.continuous_start, rule.cas_continuous_start),
                        min(rule.continuous_end, rule.cas_continuous_end),
                    )
                else:
                    specials[day] = (rule.continuous_start, rule.continuous_end)
        return ExchangeCalendar(
            holidays=frozenset(holidays),
            known_trading_dates=None,
            special_sessions=specials,
            calendar_complete=self.calendar_complete,
        )

    def to_dict(self) -> dict[str, object]:
        """Serialize to a deterministic JSON-compatible dictionary."""
        return {
            "schema_version": self.schema_version,
            "exchange": self.exchange,
            "segment": self.segment,
            "calendar_version": self.calendar_version,
            "snapshot_id": self.snapshot_id,
            "coverage_start": self.coverage_start.isoformat(),
            "coverage_end": self.coverage_end.isoformat(),
            "timezone": self.timezone,
            "calendar_complete": self.calendar_complete,
            "review_status": self.review_status,
            "supersedes_version": self.supersedes_version,
            "change_record": self.change_record,
            "sources": [s.to_dict() for s in self.sources],
            "schedule_windows": [w.to_dict() for w in self.schedule_windows],
            "day_rules": [self.day_rules[d].to_dict() for d in sorted(self.day_rules)],
            "weekend_holidays": [
                {"date": d.isoformat(), "description": desc}
                for d, desc in sorted(self.weekend_holidays)
            ],
            "pending_dates": sorted(d.isoformat() for d in self.pending_dates),
        }


def _collapse_calendar_ranges(days: Sequence[date]) -> tuple[str, ...]:
    if not days:
        return ()
    ordered = sorted(set(days))
    ranges: list[str] = []
    start = prev = ordered[0]
    for day in ordered[1:]:
        if day == prev + timedelta(days=1):
            prev = day
            continue
        ranges.append(
            start.isoformat() if start == prev else f"{start.isoformat()}..{prev.isoformat()}"
        )
        start = prev = day
    ranges.append(
        start.isoformat() if start == prev else f"{start.isoformat()}..{prev.isoformat()}"
    )
    return tuple(ranges)


class CompositeCalendarResolver:
    """Deterministic multi-snapshot calendar resolver handling year boundaries & supersession.

    Rules:
    - Exact duplicate snapshots are deduplicated.
    - Duplicate ``calendar_version`` strings with differing content are rejected.
    - Supersession follows explicit ``supersedes_version`` links; cycles or multiple
      snapshots superseding the same version are rejected.
    - Any date covered by multiple snapshots without a unique transitive superseding
      winner raises :class:`CalendarError`.
    - Dates covered by no snapshot never fall back to an assumed regular weekday; they
      resolve as unverified ``pending_session`` and fail ``is_complete_for_range()``.
    """

    def __init__(self, snapshots: Sequence[TradingCalendarSnapshot]) -> None:
        if not snapshots:
            raise CalendarError("CompositeCalendarResolver requires at least one snapshot.")
        by_version: dict[str, TradingCalendarSnapshot] = {}
        for snap in snapshots:
            if not isinstance(snap, TradingCalendarSnapshot):
                raise CalendarError(
                    "CompositeCalendarResolver accepts TradingCalendarSnapshot instances only."
                )
            if snap.exchange != "NSE":
                raise CalendarError(
                    f"Calendar snapshot {snap.calendar_version!r} exchange must be 'NSE'."
                )
            if snap.segment not in {"NSE_EQ", "Capital Market"}:
                raise CalendarError(
                    f"Calendar snapshot {snap.calendar_version!r} has unsupported segment "
                    f"{snap.segment!r}."
                )
            if snap.timezone != DEFAULT_EXCHANGE_TIMEZONE:
                raise CalendarError(
                    f"Calendar snapshot {snap.calendar_version!r} timezone must be "
                    f"{DEFAULT_EXCHANGE_TIMEZONE!r}."
                )
            existing = by_version.get(snap.calendar_version)
            if existing is not None:
                if existing.to_dict() != snap.to_dict():
                    raise CalendarError(
                        f"Conflicting snapshots share calendar_version {snap.calendar_version!r}."
                    )
                continue
            by_version[snap.calendar_version] = snap

        # Build supersession graph and reject ambiguous forks or cycles.
        supersedes_map: dict[str, str] = {}
        superseded_by: dict[str, str] = {}
        for version, snap in by_version.items():
            target = snap.supersedes_version
            if target is None:
                continue
            if target == version:
                raise CalendarError(f"Calendar snapshot {version!r} cannot supersede itself.")
            if target in superseded_by and superseded_by[target] != version:
                raise CalendarError(
                    f"Ambiguous supersession: both {superseded_by[target]!r} and {version!r} "
                    f"claim to supersede {target!r}."
                )
            supersedes_map[version] = target
            superseded_by[target] = version

        for version in by_version:
            seen: set[str] = set()
            cur: str | None = version
            while cur is not None:
                if cur in seen:
                    raise CalendarError(
                        f"Supersession cycle detected involving calendar_version {cur!r}."
                    )
                seen.add(cur)
                cur = supersedes_map.get(cur)

        def _supersedes_transitively(candidate: str, other: str) -> bool:
            cur = supersedes_map.get(candidate)
            while cur is not None:
                if cur == other:
                    return True
                cur = supersedes_map.get(cur)
            return False

        # Validate every boundary-segmented interval for unambiguous winners.
        ordered_all = sorted(
            by_version.values(),
            key=lambda s: (s.coverage_start, s.coverage_end, s.calendar_version),
        )
        points = sorted(
            {p for s in ordered_all for p in (s.coverage_start, s.coverage_end + timedelta(days=1))}
        )
        date_segments: list[tuple[date, date, TradingCalendarSnapshot]] = []
        active_versions: set[str] = set()
        used_winners_on_overlap: set[str] = set()
        superseded_set: set[str] = set()

        for start_pt, end_excl in itertools.pairwise(points):
            seg_end = end_excl - timedelta(days=1)
            covering = [
                s for s in ordered_all if s.coverage_start <= start_pt and s.coverage_end >= seg_end
            ]
            if not covering:
                continue
            if len(covering) == 1:
                winner = covering[0]
            else:
                winners = [
                    cand
                    for cand in covering
                    if all(
                        cand.calendar_version == other.calendar_version
                        or _supersedes_transitively(cand.calendar_version, other.calendar_version)
                        for other in covering
                    )
                ]
                if len(winners) != 1:
                    names = ", ".join(sorted(s.calendar_version for s in covering))
                    raise CalendarError(
                        "Ambiguous overlapping calendar snapshots covering "
                        f"{start_pt.isoformat()}..{seg_end.isoformat()}: {names}."
                    )
                winner = winners[0]
                used_winners_on_overlap.add(winner.calendar_version)
                for other in covering:
                    if other.calendar_version != winner.calendar_version:
                        superseded_set.add(other.calendar_version)
            active_versions.add(winner.calendar_version)
            if (
                date_segments
                and date_segments[-1][2].calendar_version == winner.calendar_version
                and date_segments[-1][1] + timedelta(days=1) == start_pt
            ):
                prev_start, _, prev_snap = date_segments[-1]
                date_segments[-1] = (prev_start, seg_end, prev_snap)
            else:
                date_segments.append((start_pt, seg_end, winner))

        self._segments: tuple[tuple[date, date, TradingCalendarSnapshot], ...] = tuple(
            date_segments
        )
        self.all_snapshots: tuple[TradingCalendarSnapshot, ...] = tuple(ordered_all)
        self.active_snapshots: tuple[TradingCalendarSnapshot, ...] = tuple(
            s for s in ordered_all if s.calendar_version in active_versions
        )
        self.superseded_versions: tuple[str, ...] = tuple(sorted(superseded_set))
        self.supersession_links: Mapping[str, str] = MappingProxyType(
            {
                ver: supersedes_map[ver]
                for ver in sorted(supersedes_map)
                if supersedes_map[ver] in by_version
            }
        )
        self.coverage_start: date = self._segments[0][0]
        self.coverage_end: date = self._segments[-1][1]

        if len(self.active_snapshots) == 1:
            only = self.active_snapshots[0]
            self.calendar_version: str = only.calendar_version
            self.snapshot_id: str = only.snapshot_id
        else:
            self.calendar_version = "composite:" + "+".join(
                s.calendar_version for s in self.active_snapshots
            )
            identity_payload = json.dumps(
                [
                    {
                        "calendar_version": s.calendar_version,
                        "coverage_end": s.coverage_end.isoformat(),
                        "coverage_start": s.coverage_start.isoformat(),
                        "snapshot_id": s.snapshot_id,
                    }
                    for s in self.active_snapshots
                ],
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            self.snapshot_id = f"composite_{hashlib.sha256(identity_payload).hexdigest()[:16]}"

        source_by_key: dict[tuple[str, str | None], CalendarSourceRef] = {}
        for snap in self.active_snapshots:
            for src in snap.sources:
                source_by_key[(src.source_id, src.sha256)] = src
        self.sources: tuple[CalendarSourceRef, ...] = tuple(
            source_by_key[k] for k in sorted(source_by_key)
        )
        pending: set[date] = set()
        for seg_start, seg_end, snap in self._segments:
            for p_day in snap.pending_dates:
                if seg_start <= p_day <= seg_end:
                    pending.add(p_day)
        self.pending_dates: frozenset[date] = frozenset(pending)
        self.calendar_complete: bool = self.is_complete_for_range(
            self.coverage_start, self.coverage_end
        )[0]

    def _segment_for_date(self, trading_date: date) -> TradingCalendarSnapshot | None:
        for seg_start, seg_end, snap in self._segments:
            if seg_start <= trading_date <= seg_end:
                return snap
        return None

    def is_complete_for_range(self, start: date, end: date) -> tuple[bool, str]:
        """Verify complete, unambiguous, verified calendar coverage for ``[start, end]``."""
        if end < start:
            return False, "INVALID_RANGE"
        issues: list[str] = []
        missing_days: list[date] = []
        covered_runs: list[tuple[date, date, TradingCalendarSnapshot]] = []

        cursor = start
        while cursor <= end:
            snap = self._segment_for_date(cursor)
            if snap is None:
                missing_days.append(cursor)
                cursor += timedelta(days=1)
                continue
            seg_end = min(
                end,
                next(s_end for s_start, s_end, s in self._segments if s_start <= cursor <= s_end),
            )
            covered_runs.append((cursor, seg_end, snap))
            cursor = seg_end + timedelta(days=1)

        if missing_days:
            missing_ranges = ",".join(_collapse_calendar_ranges(missing_days))
            issues.append(f"MISSING_CALENDAR_COVERAGE({missing_ranges})")

        for run_start, run_end, snap in covered_runs:
            ok, reason = snap.is_complete_for_range(run_start, run_end)
            if not ok:
                issues.append(f"{snap.calendar_version}:{reason}")
            unverified_windows = sorted(
                w.schedule_id
                for w in snap.schedule_windows
                if not w.is_verified
                and w.effective_from <= run_end
                and (w.effective_to is None or w.effective_to >= run_start)
            )
            if unverified_windows:
                issues.append(
                    f"{snap.calendar_version}:UNVERIFIED_SCHEDULE_WINDOWS("
                    f"{','.join(unverified_windows)})"
                )

        if issues:
            return False, "; ".join(dict.fromkeys(issues))
        return True, "VERIFIED_COMPLETE"

    def resolve_day(
        self,
        trading_date: date,
        *,
        cas_eligible: bool | None = None,
        cas_eligible_as_of_date: date | None = None,
        historical_cas_eligibility_confirmed: bool = False,
    ) -> ResolvedCalendarDay:
        """Resolve one date using the unique active snapshot covering it."""
        snap = self._segment_for_date(trading_date)
        if snap is None:
            return ResolvedCalendarDay(
                trading_date=trading_date,
                day_type=CalendarDayType.PENDING_SESSION.value,
                is_trading_day=False,
                is_verified=False,
                reason="No calendar snapshot covers this date.",
                schedule=None,
                eligibility_status="NOT_ASSESSED",
                continuous_slots_ist=(),
                closing_auction_slots_ist=(),
                source_refs=(),
            )
        return snap.resolve_day(
            trading_date,
            cas_eligible=cas_eligible,
            cas_eligible_as_of_date=cas_eligible_as_of_date,
            historical_cas_eligibility_confirmed=historical_cas_eligibility_confirmed,
        )

    def to_exchange_calendar(self) -> ExchangeCalendar:
        """Merge active day rules into a legacy ``ExchangeCalendar`` (never marks complete
        unless the full composite range is verified complete)."""
        holidays: set[date] = set(self.pending_dates)
        specials: dict[date, tuple[time, time]] = {}
        for seg_start, seg_end, snap in self._segments:
            for day, rule in snap.day_rules.items():
                if not (seg_start <= day <= seg_end):
                    continue
                if not rule.is_trading_day:
                    holidays.add(day)
                elif (
                    rule.day_type
                    in {
                        CalendarDayType.SPECIAL_SESSION.value,
                        CalendarDayType.MUHURAT_SESSION.value,
                        CalendarDayType.SHORTENED_SESSION.value,
                        CalendarDayType.TIMING_CHANGE.value,
                    }
                    and rule.continuous_start is not None
                    and rule.continuous_end is not None
                ):
                    if (
                        rule.cas_continuous_start is not None
                        and rule.cas_continuous_end is not None
                    ):
                        specials[day] = (
                            max(rule.continuous_start, rule.cas_continuous_start),
                            min(rule.continuous_end, rule.cas_continuous_end),
                        )
                    else:
                        specials[day] = (rule.continuous_start, rule.continuous_end)
        return ExchangeCalendar(
            holidays=frozenset(holidays),
            known_trading_dates=None,
            special_sessions=specials,
            calendar_complete=self.calendar_complete,
        )

    def to_dict(self) -> dict[str, object]:
        """Serialize deterministic composite coverage & supersession metadata."""
        return {
            "calendar_version": self.calendar_version,
            "snapshot_id": self.snapshot_id,
            "coverage_start": self.coverage_start.isoformat(),
            "coverage_end": self.coverage_end.isoformat(),
            "calendar_complete": self.calendar_complete,
            "active_versions": [s.calendar_version for s in self.active_snapshots],
            "superseded_versions": list(self.superseded_versions),
            "supersession_links": dict(self.supersession_links),
            "pending_dates": sorted(d.isoformat() for d in self.pending_dates),
            "segments": [
                {
                    "start": seg_start.isoformat(),
                    "end": seg_end.isoformat(),
                    "calendar_version": snap.calendar_version,
                    "snapshot_id": snap.snapshot_id,
                }
                for seg_start, seg_end, snap in self._segments
            ],
        }


def load_calendar_snapshot(path: Path) -> TradingCalendarSnapshot:
    """Load and strictly validate a versioned ``TradingCalendarSnapshot`` JSON file."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CalendarError(f"Unable to read calendar snapshot {path.name}: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise CalendarError("Calendar snapshot root must be a JSON object.")

    raw_sources = payload.get("sources")
    if not isinstance(raw_sources, Sequence) or isinstance(raw_sources, (str, bytes)):
        raise CalendarError("Calendar snapshot 'sources' must be a JSON array.")
    sources: list[CalendarSourceRef] = []
    for idx, item in enumerate(raw_sources):
        if not isinstance(item, Mapping):
            raise CalendarError(f"sources[{idx}] must be a JSON object.")
        sources.append(
            CalendarSourceRef(
                source_id=str(item.get("source_id", "")),
                source_url=str(item.get("source_url", "")),
                title=str(item.get("title", "")),
                circular_ref=str(item.get("circular_ref", "")),
                published_on=_parse_date_strict(
                    item.get("published_on"), f"sources[{idx}].published_on"
                ),
                retrieved_at_utc=str(item.get("retrieved_at_utc", "")),
                covered_from=_parse_date_strict(
                    item.get("covered_from"), f"sources[{idx}].covered_from"
                ),
                covered_to=_parse_date_strict(item.get("covered_to"), f"sources[{idx}].covered_to"),
                exchange_segment=str(item.get("exchange_segment", "")),
                timezone=str(item.get("timezone", DEFAULT_EXCHANGE_TIMEZONE)),
                sha256=(str(item["sha256"]).lower() if item.get("sha256") is not None else None),
                review_status=str(item.get("review_status", "pending_review")),
                notes=str(item.get("notes", "")),
            )
        )

    raw_windows = payload.get("schedule_windows", [])
    if not isinstance(raw_windows, Sequence) or isinstance(raw_windows, (str, bytes)):
        raise CalendarError("schedule_windows must be a JSON array.")
    windows: list[ScheduleWindowRef] = []
    for idx, item in enumerate(raw_windows):
        if not isinstance(item, Mapping):
            raise CalendarError(f"schedule_windows[{idx}] must be a JSON object.")
        refs = item.get("source_refs", [])
        if not isinstance(refs, Sequence) or isinstance(refs, (str, bytes)):
            raise CalendarError(f"schedule_windows[{idx}].source_refs must be a list.")
        window_verified = item.get("is_verified", False)
        if not isinstance(window_verified, bool):
            raise CalendarError(f"schedule_windows[{idx}].is_verified must be a bool.")
        windows.append(
            ScheduleWindowRef(
                schedule_id=str(item.get("schedule_id", "")),
                version=str(item.get("version", "")),
                effective_from=_parse_date_strict(
                    item.get("effective_from"), f"schedule_windows[{idx}].effective_from"
                ),
                effective_to=_parse_optional_date(
                    item.get("effective_to"), f"schedule_windows[{idx}].effective_to"
                ),
                source_refs=tuple(str(r) for r in refs),
                notes=str(item.get("notes", "")),
                continuous_start=_parse_optional_time(
                    item.get("continuous_start"), f"schedule_windows[{idx}].continuous_start"
                ),
                continuous_end=_parse_optional_time(
                    item.get("continuous_end"), f"schedule_windows[{idx}].continuous_end"
                ),
                cas_continuous_start=_parse_optional_time(
                    item.get("cas_continuous_start"),
                    f"schedule_windows[{idx}].cas_continuous_start",
                ),
                cas_continuous_end=_parse_optional_time(
                    item.get("cas_continuous_end"),
                    f"schedule_windows[{idx}].cas_continuous_end",
                ),
                closing_auction_start=_parse_optional_time(
                    item.get("closing_auction_start"),
                    f"schedule_windows[{idx}].closing_auction_start",
                ),
                closing_auction_end=_parse_optional_time(
                    item.get("closing_auction_end"),
                    f"schedule_windows[{idx}].closing_auction_end",
                ),
                closing_auction_wall_window=(
                    str(item["closing_auction_wall_window"])
                    if item.get("closing_auction_wall_window") is not None
                    else None
                ),
                is_verified=window_verified,
            )
        )

    raw_rules = payload.get("day_rules", [])
    if not isinstance(raw_rules, Sequence) or isinstance(raw_rules, (str, bytes)):
        raise CalendarError("day_rules must be a JSON array.")
    rules: dict[date, CalendarDayRule] = {}
    for idx, item in enumerate(raw_rules):
        if not isinstance(item, Mapping):
            raise CalendarError(f"day_rules[{idx}] must be a JSON object.")
        day = _parse_date_strict(item.get("trading_date"), f"day_rules[{idx}].trading_date")
        if day in rules:
            raise CalendarError(f"Duplicate day_rules entry for {day.isoformat()}.")
        refs = item.get("source_refs", [])
        if not isinstance(refs, Sequence) or isinstance(refs, (str, bytes)):
            raise CalendarError(f"day_rules[{idx}].source_refs must be a list.")
        is_verified = item.get("is_verified", False)
        if not isinstance(is_verified, bool):
            raise CalendarError(f"day_rules[{idx}].is_verified must be a bool.")
        raw_extra = item.get("extra_continuous_windows", [])
        if not isinstance(raw_extra, list):
            raise CalendarError(f"day_rules[{idx}].extra_continuous_windows must be a JSON array.")
        extra_windows: list[tuple[time, time]] = []
        for widx, pair in enumerate(raw_extra):
            if not isinstance(pair, list) or len(pair) != 2:
                raise CalendarError(
                    f"day_rules[{idx}].extra_continuous_windows[{widx}] must be [start, end]."
                )
            w_start = _parse_optional_time(
                pair[0], f"day_rules[{idx}].extra_continuous_windows[{widx}][0]"
            )
            w_end = _parse_optional_time(
                pair[1], f"day_rules[{idx}].extra_continuous_windows[{widx}][1]"
            )
            if w_start is None or w_end is None:
                raise CalendarError(
                    f"day_rules[{idx}].extra_continuous_windows[{widx}] bounds cannot be null."
                )
            extra_windows.append((w_start, w_end))
        rules[day] = CalendarDayRule(
            trading_date=day,
            day_type=str(item.get("day_type", "")),
            reason=str(item.get("reason", "")),
            source_refs=tuple(str(r) for r in refs),
            pre_open_start=_parse_optional_time(
                item.get("pre_open_start"), f"day_rules[{idx}].pre_open_start"
            ),
            pre_open_end=_parse_optional_time(
                item.get("pre_open_end"), f"day_rules[{idx}].pre_open_end"
            ),
            continuous_start=_parse_optional_time(
                item.get("continuous_start"), f"day_rules[{idx}].continuous_start"
            ),
            continuous_end=_parse_optional_time(
                item.get("continuous_end"), f"day_rules[{idx}].continuous_end"
            ),
            cas_continuous_start=_parse_optional_time(
                item.get("cas_continuous_start"), f"day_rules[{idx}].cas_continuous_start"
            ),
            cas_continuous_end=_parse_optional_time(
                item.get("cas_continuous_end"), f"day_rules[{idx}].cas_continuous_end"
            ),
            closing_auction_start=_parse_optional_time(
                item.get("closing_auction_start"), f"day_rules[{idx}].closing_auction_start"
            ),
            closing_auction_end=_parse_optional_time(
                item.get("closing_auction_end"), f"day_rules[{idx}].closing_auction_end"
            ),
            closing_auction_wall_window=(
                str(item["closing_auction_wall_window"])
                if item.get("closing_auction_wall_window") is not None
                else None
            ),
            expected_schedule_id=(
                str(item["expected_schedule_id"])
                if item.get("expected_schedule_id") is not None
                else None
            ),
            is_verified=is_verified,
            notes=str(item.get("notes", "")),
            extra_continuous_windows=tuple(extra_windows),
        )

    raw_weekend = payload.get("weekend_holidays", [])
    weekend_holidays: list[tuple[date, str]] = []
    if isinstance(raw_weekend, Sequence) and not isinstance(raw_weekend, (str, bytes)):
        for idx, item in enumerate(raw_weekend):
            if not isinstance(item, Mapping):
                raise CalendarError(f"weekend_holidays[{idx}] must be an object.")
            weekend_holidays.append(
                (
                    _parse_date_strict(item.get("date"), f"weekend_holidays[{idx}].date"),
                    str(item.get("description", "")),
                )
            )

    raw_pending = payload.get("pending_dates", [])
    if not isinstance(raw_pending, Sequence) or isinstance(raw_pending, (str, bytes)):
        raise CalendarError("pending_dates must be a JSON array.")
    pending_dates = frozenset(
        _parse_date_strict(item, f"pending_dates[{idx}]") for idx, item in enumerate(raw_pending)
    )

    complete = payload.get("calendar_complete", False)
    if not isinstance(complete, bool):
        raise CalendarError("calendar_complete must be an actual bool.")

    return TradingCalendarSnapshot(
        exchange=str(payload.get("exchange", "")),
        segment=str(payload.get("segment", "")),
        calendar_version=str(payload.get("calendar_version", "")),
        snapshot_id=str(payload.get("snapshot_id", "")),
        coverage_start=_parse_date_strict(payload.get("coverage_start"), "coverage_start"),
        coverage_end=_parse_date_strict(payload.get("coverage_end"), "coverage_end"),
        timezone=str(payload.get("timezone", "")),
        sources=tuple(sources),
        day_rules=rules,
        schedule_windows=tuple(windows),
        weekend_holidays=tuple(weekend_holidays),
        pending_dates=pending_dates,
        calendar_complete=complete,
        review_status=str(payload.get("review_status", "partial")),
        supersedes_version=(
            str(payload["supersedes_version"])
            if payload.get("supersedes_version") is not None
            else None
        ),
        change_record=str(payload.get("change_record", "")),
        schema_version=str(payload.get("schema_version", CALENDAR_SCHEMA_VERSION)),
    )


def load_exchange_calendar_json(path: Path) -> ExchangeCalendar:
    """Load either a legacy flat calendar JSON or a versioned ``TradingCalendarSnapshot``."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CalendarError(f"Unable to read calendar file {path.name}: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise CalendarError("Calendar JSON root must be an object.")
    if "day_rules" in payload or "calendar_version" in payload:
        return load_calendar_snapshot(path).to_exchange_calendar()

    complete = payload.get("calendar_complete", False)
    if not isinstance(complete, bool):
        raise CalendarError("calendar_complete must be an actual bool.")
    try:
        holidays = frozenset(date.fromisoformat(item) for item in payload.get("holidays", []))
        known_raw = payload.get("known_trading_dates")
        known = (
            None if known_raw is None else frozenset(date.fromisoformat(item) for item in known_raw)
        )
        specials_raw = payload.get("special_sessions", {})
        if not isinstance(specials_raw, Mapping):
            raise CalendarError("special_sessions must be an object mapping date to [start, end].")
        specials: dict[date, tuple[time, time]] = {}
        for day, bounds in specials_raw.items():
            if not isinstance(bounds, list) or len(bounds) != 2:
                raise CalendarError(f"special_sessions[{day}] must contain exactly [start, end].")
            specials[date.fromisoformat(day)] = (
                time.fromisoformat(bounds[0]),
                time.fromisoformat(bounds[1]),
            )
    except (TypeError, ValueError) as exc:
        raise CalendarError(f"Invalid calendar fields: {exc}") from exc
    return ExchangeCalendar(
        holidays=holidays,
        known_trading_dates=known,
        special_sessions=specials,
        calendar_complete=complete,
    )
