"""Versioned 5-minute grid, session schedule, and completeness helpers (Phase 3.1).

Reuses Phase 1/2 :class:`ExchangeCalendar` and :mod:`fuzzy_journey.data.validation.schedules`
directly so feature-engine session checks never duplicate or contradict canonical CAS
classification rules.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from types import MappingProxyType
from typing import Literal
from zoneinfo import ZoneInfo

from fuzzy_journey.data.canonical.models import CanonicalCandle
from fuzzy_journey.data.corporate_actions.models import (
    AdjustmentPolicyError,
    resolve_price_basis,
)
from fuzzy_journey.data.validation.candles import ExchangeCalendar
from fuzzy_journey.data.validation.schedules import (
    CAS_INITIAL_EFFECTIVE_DATE,
    NSE_EQ_CAS_FROM_2026_12_07_V1,
    NSE_EQ_CAS_PRE_2026_12_07_V1,
    NSE_EQ_NON_CAS_V1,
    NSE_EQ_PRE_CAS_V2,
    NSE_EQ_UNCONFIRMED_CAS_LEGACY_V2,
    NSE_EQ_UNCONFIRMED_CAS_REVISED_V2,
    SESSION_CLASS_CONTINUOUS,
    SESSION_CLASSIFICATION_VERSION,
    SessionSchedule,
    classify_bar_time,
    resolve_session_schedule,
)
from fuzzy_journey.features.models import (
    CalendarValidationStatus,
    CompletenessBoundaryMode,
    FeatureInputError,
    SessionCompleteness,
    SessionCompletenessReport,
)

BAR_INTERVAL_MINUTES = 5
_BAR_DURATION = timedelta(minutes=BAR_INTERVAL_MINUTES)

SessionStatus = Literal[
    "COMPLETE",
    "INCOMPLETE",
    "PRE_OPEN",
    "IN_PROGRESS",
    "IN_PROGRESS_INCOMPLETE",
    "MISSING_SESSION",
    "NOT_ASSESSED",
]
BatchCompletenessStatus = Literal[
    "COMPLETE",
    "INCOMPLETE",
    "PRE_OPEN",
    "IN_PROGRESS",
    "MISSING_SESSIONS",
    "NOT_ASSESSED",
]

_BUILTIN_REGULAR_SCHEDULES: Mapping[str, SessionSchedule] = MappingProxyType(
    {
        schedule.schedule_id: schedule
        for schedule in (
            NSE_EQ_PRE_CAS_V2,
            NSE_EQ_NON_CAS_V1,
            NSE_EQ_CAS_PRE_2026_12_07_V1,
            NSE_EQ_CAS_FROM_2026_12_07_V1,
            NSE_EQ_UNCONFIRMED_CAS_LEGACY_V2,
            NSE_EQ_UNCONFIRMED_CAS_REVISED_V2,
        )
    }
)

# Semantic reconciliation between Phase 2 built-in schedule IDs and required
# date-specific historical_cas_eligibility_status evidence (R2).
_EXPECTED_ELIGIBILITY_BY_SCHEDULE_ID: Mapping[str, str] = MappingProxyType(
    {
        NSE_EQ_PRE_CAS_V2.schedule_id: "NOT_APPLICABLE",
        NSE_EQ_NON_CAS_V1.schedule_id: "CONFIRMED_NOT_ELIGIBLE",
        NSE_EQ_CAS_PRE_2026_12_07_V1.schedule_id: "CONFIRMED_ELIGIBLE",
        NSE_EQ_CAS_FROM_2026_12_07_V1.schedule_id: "CONFIRMED_ELIGIBLE",
        NSE_EQ_UNCONFIRMED_CAS_LEGACY_V2.schedule_id: "NOT_ASSESSED",
        NSE_EQ_UNCONFIRMED_CAS_REVISED_V2.schedule_id: "NOT_ASSESSED",
    }
)


_RESERVED_SCHEDULE_IDS: frozenset[str] = frozenset(_BUILTIN_REGULAR_SCHEDULES) | {
    "special_session_override_v2"
}


def _require_date_only(value: object, name: str) -> date:
    if not isinstance(value, date) or isinstance(value, datetime):
        raise TypeError(f"{name} must be datetime.date, not {type(value).__name__} ({value!r}).")
    return value


def _freeze_date_set(values: object, name: str) -> frozenset[date]:
    if isinstance(values, (str, bytes, bytearray, Mapping)) or not isinstance(values, Collection):
        raise TypeError(
            f"{name} must be a collection of datetime.date objects (got {type(values).__name__})."
        )
    copied: set[date] = set()
    for idx, item in enumerate(values):
        copied.add(_require_date_only(item, f"{name}[{idx}]"))
    return frozenset(copied)


def _validate_special_bounds(day: date, start: object, end: object, label: str) -> None:
    if not isinstance(start, time) or not isinstance(end, time):
        raise TypeError(f"{label} bounds for {day.isoformat()} must be datetime.time instances.")
    if start.tzinfo is not None or end.tzinfo is not None:
        raise ValueError(
            f"{label} bounds for {day.isoformat()} must be naive IST local times "
            "(tzinfo must be None)."
        )
    if end < start:
        raise ValueError(
            f"{label} continuous_end ({end.isoformat()}) precedes start ({start.isoformat()}) "
            f"for {day.isoformat()}."
        )
    for name, bound in (("start", start), ("end", end)):
        if bound.minute % BAR_INTERVAL_MINUTES != 0 or bound.second != 0 or bound.microsecond != 0:
            raise ValueError(
                f"{label} {name} time {bound.isoformat()} for {day.isoformat()} must align to the "
                f"{BAR_INTERVAL_MINUTES}-minute bar-start grid."
            )


def _freeze_calendar(calendar: ExchangeCalendar | None) -> ExchangeCalendar | None:
    if calendar is None:
        return None
    if not isinstance(calendar, ExchangeCalendar):
        raise TypeError(
            f"calendar must be ExchangeCalendar | None (got {type(calendar).__name__})."
        )
    # R13: Never coerce truthy strings/ints (e.g. "false", 1) into calendar authority.
    if not isinstance(calendar.calendar_complete, bool):
        raise TypeError(
            "calendar.calendar_complete must be a bool "
            f"(got {type(calendar.calendar_complete).__name__}: {calendar.calendar_complete!r})."
        )
    frozen_holidays = _freeze_date_set(calendar.holidays, "calendar.holidays")
    frozen_known = (
        _freeze_date_set(calendar.known_trading_dates, "calendar.known_trading_dates")
        if calendar.known_trading_dates is not None
        else None
    )
    if not isinstance(calendar.special_sessions, Mapping):
        raise TypeError(
            "calendar.special_sessions must be a mapping of date to (start, end) "
            f"(got {type(calendar.special_sessions).__name__})."
        )
    copied_special: dict[date, tuple[time, time]] = {}
    for day, bounds in calendar.special_sessions.items():
        _require_date_only(day, "calendar.special_sessions key")
        if (
            isinstance(bounds, (str, bytes, bytearray))
            or not isinstance(bounds, Sequence)
            or len(bounds) != 2
        ):
            raise ValueError(
                f"calendar.special_sessions[{day.isoformat()}] must be a (start, end) pair."
            )
        start, end = bounds
        _validate_special_bounds(day, start, end, "calendar.special_sessions")
        copied_special[day] = (start, end)
    return ExchangeCalendar(
        holidays=frozen_holidays,
        known_trading_dates=frozen_known,
        special_sessions=MappingProxyType(copied_special),
        calendar_complete=calendar.calendar_complete,
    )


@dataclass(frozen=True)
class SessionContext:
    """Optional immutable calendar and completeness boundary for Phase 3.1 validation.

    When omitted (or when ``calendar`` lacks ``calendar_complete=True`` /
    ``known_trading_dates``), the engine still validates 5-minute IST grid alignment,
    built-in versioned schedule ID/version/date-window/bar-time bounds, and rejects
    weekends without an explicit special session, while reporting
    ``calendar_validation_status = "NOT_ASSESSED"``.
    """

    calendar: ExchangeCalendar | None = None
    expected_from_date: date | None = None
    expected_to_date: date | None = None
    session_complete_as_of_utc: datetime | None = None
    assume_historical_complete: bool = False
    cas_eligible: bool | None = None
    cas_eligible_as_of_date: date | None = None
    historical_cas_eligibility_confirmed: bool = False
    special_schedules: Mapping[date, SessionSchedule] = field(
        default_factory=lambda: MappingProxyType({})
    )
    quarantined_slots_by_date: Mapping[date, tuple[str, ...]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    allowed_price_bases: frozenset[str] | None = None
    corporate_action_ex_dates: frozenset[date] = frozenset()
    block_unhandled_corporate_actions: bool = True

    def __post_init__(self) -> None:
        frozen_cal = _freeze_calendar(self.calendar)
        object.__setattr__(self, "calendar", frozen_cal)

        if self.expected_from_date is not None:
            _require_date_only(self.expected_from_date, "expected_from_date")
        if self.expected_to_date is not None:
            _require_date_only(self.expected_to_date, "expected_to_date")
        if (
            self.expected_from_date is not None
            and self.expected_to_date is not None
            and self.expected_from_date > self.expected_to_date
        ):
            raise ValueError(
                f"expected_from_date ({self.expected_from_date}) must be <= "
                f"expected_to_date ({self.expected_to_date})."
            )

        if self.session_complete_as_of_utc is not None:
            as_of = self.session_complete_as_of_utc
            if as_of.tzinfo is None or as_of.utcoffset() != timedelta(0):
                raise ValueError("session_complete_as_of_utc must be timezone-aware UTC (+00:00).")

        if not isinstance(self.assume_historical_complete, bool):
            raise TypeError("assume_historical_complete must be a bool.")
        if self.assume_historical_complete and self.session_complete_as_of_utc is not None:
            raise ValueError(
                "Specify either session_complete_as_of_utc or assume_historical_complete=True, "
                "not both."
            )

        if self.cas_eligible is not None and not isinstance(self.cas_eligible, bool):
            raise TypeError(
                f"cas_eligible must be bool | None (got {type(self.cas_eligible).__name__})."
            )
        if self.cas_eligible_as_of_date is not None:
            _require_date_only(self.cas_eligible_as_of_date, "cas_eligible_as_of_date")
        if not isinstance(self.historical_cas_eligibility_confirmed, bool):
            raise TypeError(
                "historical_cas_eligibility_confirmed must be a bool "
                f"(got {type(self.historical_cas_eligibility_confirmed).__name__}: "
                f"{self.historical_cas_eligibility_confirmed!r})."
            )

        if not isinstance(self.special_schedules, Mapping):
            raise TypeError(
                "special_schedules must be a mapping "
                f"(got {type(self.special_schedules).__name__})."
            )
        copied_special: dict[date, SessionSchedule] = {}
        for day, sched in self.special_schedules.items():
            _require_date_only(day, "special_schedules key")
            if not isinstance(sched, SessionSchedule):
                raise TypeError(
                    f"special_schedules value must be SessionSchedule (got {type(sched).__name__})."
                )
            if not isinstance(sched.schedule_id, str) or not isinstance(sched.version, str):
                raise TypeError(
                    f"special_schedules entry for {day.isoformat()} requires string "
                    "schedule_id and version."
                )
            if not sched.schedule_id.strip() or not sched.version.strip():
                raise ValueError(
                    f"special_schedules entry for {day.isoformat()} requires non-empty "
                    "schedule_id and version."
                )
            if (
                sched.schedule_id != sched.schedule_id.strip()
                or sched.version != sched.version.strip()
            ):
                raise ValueError(
                    f"special_schedules entry for {day.isoformat()} must not have leading or "
                    f"trailing whitespace in schedule_id/version "
                    f"({sched.schedule_id!r}, {sched.version!r})."
                )
            # R12: Block reserved built-in schedule IDs so custom schedules cannot bypass R2.
            if sched.schedule_id in _RESERVED_SCHEDULE_IDS:
                raise ValueError(
                    f"special_schedules cannot reuse reserved built-in schedule_id "
                    f"{sched.schedule_id!r} for {day.isoformat()}."
                )
            if sched.effective_from is not None:
                _require_date_only(sched.effective_from, "effective_from")
                if day < sched.effective_from:
                    raise ValueError(
                        f"special schedule '{sched.schedule_id}' effective_from "
                        f"({sched.effective_from.isoformat()}) is after key {day.isoformat()}."
                    )
            if sched.effective_to is not None:
                _require_date_only(sched.effective_to, "effective_to")
                if day > sched.effective_to:
                    raise ValueError(
                        f"special schedule '{sched.schedule_id}' effective_to "
                        f"({sched.effective_to.isoformat()}) is before key {day.isoformat()}."
                    )
            _validate_special_bounds(
                day,
                sched.continuous_start,
                sched.continuous_end,
                f"special schedule '{sched.schedule_id}'",
            )
            if frozen_cal is not None and day in frozen_cal.special_sessions:
                cal_bounds = frozen_cal.special_sessions[day]
                if (sched.continuous_start, sched.continuous_end) != cal_bounds:
                    raise ValueError(
                        f"special schedule '{sched.schedule_id}' bounds "
                        f"({sched.continuous_start.isoformat()}-"
                        f"{sched.continuous_end.isoformat()}) conflicts with "
                        f"calendar.special_sessions for {day.isoformat()}."
                    )
            copied_special[day] = sched
        object.__setattr__(self, "special_schedules", MappingProxyType(copied_special))

        if not isinstance(self.quarantined_slots_by_date, Mapping):
            raise TypeError(
                "quarantined_slots_by_date must be a mapping "
                f"(got {type(self.quarantined_slots_by_date).__name__})."
            )
        copied_q: dict[date, tuple[str, ...]] = {}
        for day, slots in self.quarantined_slots_by_date.items():
            _require_date_only(day, "quarantined_slots_by_date key")
            raw_slots: object = slots
            if isinstance(raw_slots, (str, bytes, bytearray)) or not isinstance(
                raw_slots, Sequence
            ):
                raise TypeError(
                    f"quarantined_slots_by_date[{day.isoformat()}] must be a sequence of str "
                    f"(got {type(raw_slots).__name__})."
                )
            for idx, slot in enumerate(raw_slots):
                if not isinstance(slot, str):
                    raise TypeError(
                        f"quarantined_slots_by_date[{day.isoformat()}][{idx}] must be str "
                        f"(got {type(slot).__name__})."
                    )
            copied_q[day] = tuple(sorted(set(raw_slots)))
        object.__setattr__(self, "quarantined_slots_by_date", MappingProxyType(copied_q))

        if self.allowed_price_bases is not None:
            if isinstance(
                self.allowed_price_bases, (str, bytes, bytearray, Mapping)
            ) or not isinstance(self.allowed_price_bases, Collection):
                raise TypeError("allowed_price_bases must be a collection of PriceBasis names.")
            normalized_bases: set[str] = set()
            for item in self.allowed_price_bases:
                if not isinstance(item, str):
                    raise TypeError("allowed_price_bases entries must be str.")
                try:
                    normalized_bases.add(resolve_price_basis(item).value)
                except AdjustmentPolicyError as exc:
                    raise ValueError(str(exc)) from exc
            if not normalized_bases:
                raise ValueError("allowed_price_bases must not be empty when specified.")
            object.__setattr__(self, "allowed_price_bases", frozenset(normalized_bases))

        frozen_ex_dates = _freeze_date_set(
            self.corporate_action_ex_dates, "corporate_action_ex_dates"
        )
        object.__setattr__(self, "corporate_action_ex_dates", frozen_ex_dates)
        if not isinstance(self.block_unhandled_corporate_actions, bool):
            raise TypeError("block_unhandled_corporate_actions must be a bool.")

    @property
    def is_calendar_authoritative(self) -> bool:
        """True only when a trusted calendar establishes holidays/trading dates."""
        if self.calendar is None:
            return False
        return self.calendar.calendar_complete or bool(self.calendar.known_trading_dates)

    @property
    def calendar_validation_status(self) -> CalendarValidationStatus:
        """Return ``'VALIDATED'`` for authoritative calendars, else ``'NOT_ASSESSED'``."""
        return "VALIDATED" if self.is_calendar_authoritative else "NOT_ASSESSED"


def _is_expected_trading_day(day: date, session_context: SessionContext) -> bool:
    if day in session_context.special_schedules:
        return True
    cal = session_context.calendar
    if cal is not None and day in cal.special_sessions:
        return True
    # Weekends require an explicit special-session schedule even if listed in known_trading_dates.
    if day.weekday() >= 5:
        return False
    if cal is not None and cal.known_trading_dates is not None:
        return day in cal.known_trading_dates and day not in cal.holidays
    holidays = cal.holidays if cal is not None else frozenset()
    return day not in holidays


def _resolve_expected_schedule_and_status(
    day: date,
    session_context: SessionContext,
) -> tuple[SessionSchedule, str | None]:
    if day in session_context.special_schedules:
        return session_context.special_schedules[day], None
    cal = session_context.calendar
    special_bounds = cal.special_sessions.get(day) if cal is not None else None
    resolved = resolve_session_schedule(
        day,
        cas_eligible=session_context.cas_eligible,
        cas_eligible_as_of_date=session_context.cas_eligible_as_of_date,
        historical_cas_eligibility_confirmed=session_context.historical_cas_eligibility_confirmed,
        special_session_bounds=special_bounds,
    )
    return resolved.schedule, resolved.eligibility_status


def _reconcile_cas_eligibility(
    candle: CanonicalCandle,
    index: int,
    expected_elig: str,
    schedule_id: str,
) -> None:
    if candle.historical_cas_eligibility_status != expected_elig:
        raise FeatureInputError(
            f"Record {index}: schedule {schedule_id!r} requires "
            f"historical_cas_eligibility_status={expected_elig!r} "
            f"(got {candle.historical_cas_eligibility_status!r})."
        )
    if expected_elig == "CONFIRMED_ELIGIBLE" and candle.cas_eligible_status != "eligible":
        raise FeatureInputError(
            f"Record {index}: confirmed CAS schedule {schedule_id!r} requires "
            f"cas_eligible_status='eligible' (got {candle.cas_eligible_status!r})."
        )
    if expected_elig == "CONFIRMED_NOT_ELIGIBLE" and candle.cas_eligible_status != "not_eligible":
        raise FeatureInputError(
            f"Record {index}: confirmed non-CAS schedule {schedule_id!r} requires "
            f"cas_eligible_status='not_eligible' (got {candle.cas_eligible_status!r})."
        )


def _has_declared_cas_metadata(ctx: SessionContext) -> bool:
    return (
        ctx.cas_eligible is not None
        or ctx.cas_eligible_as_of_date is not None
        or ctx.historical_cas_eligibility_confirmed
    )


def _validate_special_session_cas_eligibility(
    candle: CanonicalCandle,
    index: int,
    bar_date: date,
    schedule: SessionSchedule,
    ctx: SessionContext,
) -> None:
    """Enforce identical Phase 2 CAS eligibility rules on both special-session branches (R14)."""
    if _has_declared_cas_metadata(ctx) or bar_date < CAS_INITIAL_EFFECTIVE_DATE:
        resolved = resolve_session_schedule(
            bar_date,
            cas_eligible=ctx.cas_eligible,
            cas_eligible_as_of_date=ctx.cas_eligible_as_of_date,
            historical_cas_eligibility_confirmed=ctx.historical_cas_eligibility_confirmed,
            special_session_bounds=(schedule.continuous_start, schedule.continuous_end),
        )
        _reconcile_cas_eligibility(candle, index, resolved.eligibility_status, schedule.schedule_id)
        return

    # Post-CAS (>= 2026-08-03) with SessionContext omitting all CAS flags:
    # reject impossible pre-CAS ("NOT_APPLICABLE") or unknown status strings, and
    # reject internally contradictory confirmed status pairs.
    valid_post_cas = ("CONFIRMED_ELIGIBLE", "CONFIRMED_NOT_ELIGIBLE", "NOT_ASSESSED")
    if candle.historical_cas_eligibility_status not in valid_post_cas:
        raise FeatureInputError(
            f"Record {index}: schedule {schedule.schedule_id!r} on {bar_date.isoformat()} "
            f"requires historical_cas_eligibility_status in {list(valid_post_cas)!r} "
            f"(got {candle.historical_cas_eligibility_status!r})."
        )
    if candle.historical_cas_eligibility_status in {
        "CONFIRMED_ELIGIBLE",
        "CONFIRMED_NOT_ELIGIBLE",
    }:
        _reconcile_cas_eligibility(
            candle, index, candle.historical_cas_eligibility_status, schedule.schedule_id
        )


def validate_grid_and_session(
    candle: CanonicalCandle,
    index: int,
    ist_start: datetime,
    session_context: SessionContext | None,
) -> SessionSchedule:
    """Validate 5-minute IST bar-grid alignment and versioned session schedule membership."""
    if (
        ist_start.minute % BAR_INTERVAL_MINUTES != 0
        or ist_start.second != 0
        or ist_start.microsecond != 0
    ):
        raise FeatureInputError(
            f"Record {index}: bar_start_utc ({candle.bar_start_utc}) is not aligned to the "
            f"{BAR_INTERVAL_MINUTES}-minute Asia/Kolkata bar-start grid "
            f"(got {ist_start.time().isoformat()})."
        )

    bar_date = ist_start.date()
    bar_time = ist_start.timetz().replace(tzinfo=None)
    ctx = session_context

    # 1. Explicit versioned special-session schedule in SessionContext.
    if ctx is not None and bar_date in ctx.special_schedules:
        special = ctx.special_schedules[bar_date]
        # R12: Defense-in-depth even if SessionContext was mutated post-init.
        if special.schedule_id.strip() in _RESERVED_SCHEDULE_IDS:
            raise FeatureInputError(
                f"Record {index}: special_schedules entry for {bar_date.isoformat()} cannot "
                f"reuse reserved built-in schedule_id {special.schedule_id!r}."
            )
        if candle.session_classification_version != special.version:
            raise FeatureInputError(
                f"Record {index}: session_classification_version "
                f"{candle.session_classification_version!r} does not match special schedule "
                f"version {special.version!r} for {bar_date.isoformat()}."
            )
        if candle.session_schedule_id != special.schedule_id:
            raise FeatureInputError(
                f"Record {index}: session_schedule_id {candle.session_schedule_id!r} does not "
                f"match special schedule {special.schedule_id!r} for {bar_date.isoformat()}."
            )
        # R14: Apply the same Phase 2 CAS eligibility boundary as Branch 2.
        _validate_special_session_cas_eligibility(candle, index, bar_date, special, ctx)
        if classify_bar_time(bar_time, special) != SESSION_CLASS_CONTINUOUS:
            raise FeatureInputError(
                f"Record {index}: local time {bar_time.isoformat()} is outside continuous window "
                f"of special schedule {special.schedule_id!r} ({bar_date.isoformat()})."
            )
        return special

    # 2. Explicit Phase 2 ExchangeCalendar.special_sessions entry.
    if ctx is not None and ctx.calendar is not None and bar_date in ctx.calendar.special_sessions:
        resolved = resolve_session_schedule(
            bar_date,
            cas_eligible=ctx.cas_eligible,
            cas_eligible_as_of_date=ctx.cas_eligible_as_of_date,
            historical_cas_eligibility_confirmed=ctx.historical_cas_eligibility_confirmed,
            special_session_bounds=ctx.calendar.special_sessions[bar_date],
        )
        schedule = resolved.schedule
        if candle.session_classification_version != schedule.version:
            raise FeatureInputError(
                f"Record {index}: session_classification_version "
                f"{candle.session_classification_version!r} does not match expected "
                f"{schedule.version!r}."
            )
        if candle.session_schedule_id != schedule.schedule_id:
            raise FeatureInputError(
                f"Record {index}: session_schedule_id {candle.session_schedule_id!r} does not "
                f"match expected {schedule.schedule_id!r} for special session "
                f"{bar_date.isoformat()}."
            )
        # R14 / H-E / Adv8b: Shared CAS eligibility check with Branch 1.
        _validate_special_session_cas_eligibility(candle, index, bar_date, schedule, ctx)
        if classify_bar_time(bar_time, schedule) != SESSION_CLASS_CONTINUOUS:
            raise FeatureInputError(
                f"Record {index}: local time {bar_time.isoformat()} is outside continuous window "
                f"of special session {schedule.schedule_id!r} ({bar_date.isoformat()})."
            )
        return schedule

    # 3. Built-in versioned regular/CAS schedules (never allow spoofed special overrides).
    if candle.session_classification_version != SESSION_CLASSIFICATION_VERSION:
        raise FeatureInputError(
            f"Record {index}: unsupported session_classification_version "
            f"{candle.session_classification_version!r}; expected "
            f"{SESSION_CLASSIFICATION_VERSION!r}."
        )

    if candle.session_schedule_id == "special_session_override_v2":
        raise FeatureInputError(
            f"Record {index}: session_schedule_id 'special_session_override_v2' requires an "
            f"explicit special-session entry in SessionContext for {bar_date.isoformat()}."
        )

    builtin = _BUILTIN_REGULAR_SCHEDULES.get(candle.session_schedule_id)
    if builtin is None:
        raise FeatureInputError(
            f"Record {index}: unknown session_schedule_id {candle.session_schedule_id!r}."
        )

    if builtin.effective_from is not None and bar_date < builtin.effective_from:
        raise FeatureInputError(
            f"Record {index}: date {bar_date.isoformat()} precedes effective_from "
            f"{builtin.effective_from.isoformat()} of schedule {builtin.schedule_id!r}."
        )
    if builtin.effective_to is not None and bar_date > builtin.effective_to:
        raise FeatureInputError(
            f"Record {index}: date {bar_date.isoformat()} exceeds effective_to "
            f"{builtin.effective_to.isoformat()} of schedule {builtin.schedule_id!r}."
        )

    # R1: Weekends always require an explicit special_schedules or special_sessions entry,
    # even when listed inside ExchangeCalendar.known_trading_dates.
    if bar_date.weekday() >= 5:
        raise FeatureInputError(
            f"Record {index}: weekend date {bar_date.isoformat()} is not permitted without "
            "an explicit special-session schedule in SessionContext."
        )

    cal = ctx.calendar if ctx is not None else None
    if cal is not None:
        if bar_date in cal.holidays:
            raise FeatureInputError(
                f"Record {index}: date {bar_date.isoformat()} is marked closed/holiday in calendar."
            )
        if cal.known_trading_dates is not None and bar_date not in cal.known_trading_dates:
            raise FeatureInputError(
                f"Record {index}: date {bar_date.isoformat()} is not in known_trading_dates."
            )

    # R2: Reconcile built-in schedule ID with date-specific historical CAS eligibility evidence.
    expected_elig = _EXPECTED_ELIGIBILITY_BY_SCHEDULE_ID[builtin.schedule_id]
    _reconcile_cas_eligibility(candle, index, expected_elig, builtin.schedule_id)

    if ctx is not None and _has_declared_cas_metadata(ctx):
        expected, expected_ctx_elig = _resolve_expected_schedule_and_status(bar_date, ctx)
        if candle.session_schedule_id != expected.schedule_id:
            raise FeatureInputError(
                f"Record {index}: session_schedule_id {candle.session_schedule_id!r} conflicts "
                f"with expected schedule {expected.schedule_id!r} for {bar_date.isoformat()}."
            )
        if (
            expected_ctx_elig is not None
            and candle.historical_cas_eligibility_status != expected_ctx_elig
        ):
            raise FeatureInputError(
                f"Record {index}: historical_cas_eligibility_status "
                f"{candle.historical_cas_eligibility_status!r} conflicts with expected "
                f"{expected_ctx_elig!r} for {bar_date.isoformat()}."
            )

    if classify_bar_time(bar_time, builtin) != SESSION_CLASS_CONTINUOUS:
        raise FeatureInputError(
            f"Record {index}: local time {bar_time.isoformat()} is outside continuous session "
            f"({builtin.continuous_start.isoformat()}-{builtin.continuous_end.isoformat()}) "
            f"for schedule {builtin.schedule_id!r}."
        )
    return builtin


def expected_continuous_slots(
    trading_date: date,
    schedule: SessionSchedule,
    tz: ZoneInfo,
) -> tuple[datetime, ...]:
    """Enumerate expected 5-minute bar-start IST timestamps for one continuous session."""
    current = datetime.combine(trading_date, schedule.continuous_start, tzinfo=tz)
    stop = datetime.combine(trading_date, schedule.continuous_end, tzinfo=tz)
    slots: list[datetime] = []
    while current <= stop:
        slots.append(current)
        current += _BAR_DURATION
    return tuple(slots)


def assess_vwap_completeness_so_far(
    trading_date: date,
    bar_start_ist: datetime,
    observed_prior_ist: frozenset[datetime],
    schedule: SessionSchedule,
    tz: ZoneInfo,
) -> tuple[bool, int, Literal["COMPLETE_SO_FAR", "PARTIAL_SO_FAR"]]:
    """Causally check missing expected continuous slots strictly before ``bar_start_ist``.

    ``vwap_session_opening_gap`` is a **persistent session-level causal condition**:
    once any expected opening slot before the session's first observed bar is missing,
    it remains ``True`` on the first observed bar and every subsequent bar in that
    session (because the session's ``session_vwap_proxy`` lacks its opening anchor).
    It resets to ``False`` on the next session whose opening bar is present.
    Never inspects future slots after ``bar_start_ist``, preserving zero look-ahead.
    """
    expected = expected_continuous_slots(trading_date, schedule, tz)
    prior_expected = [slot for slot in expected if slot < bar_start_ist]
    missing_prior = [slot for slot in prior_expected if slot not in observed_prior_ist]
    first_observed = min(observed_prior_ist) if observed_prior_ist else bar_start_ist
    opening_gap = any(slot < first_observed for slot in expected)
    status: Literal["COMPLETE_SO_FAR", "PARTIAL_SO_FAR"] = (
        "PARTIAL_SO_FAR" if missing_prior else "COMPLETE_SO_FAR"
    )
    return opening_gap, len(missing_prior), status


def _completeness_boundary_mode(ctx: SessionContext) -> CompletenessBoundaryMode:
    if ctx.session_complete_as_of_utc is not None:
        return "AS_OF_UTC"
    if ctx.assume_historical_complete:
        return "DECLARED_HISTORICAL_COMPLETE"
    return "UNSPECIFIED"


def _split_elapsed_and_future(
    slots: tuple[datetime, ...],
    *,
    complete_as_of_utc: datetime | None,
    assume_historical_complete: bool,
) -> tuple[tuple[datetime, ...], tuple[datetime, ...]]:
    if complete_as_of_utc is not None:
        elapsed: list[datetime] = []
        future: list[datetime] = []
        for slot in slots:
            slot_end_utc = slot.astimezone(UTC) + _BAR_DURATION
            if slot_end_utc <= complete_as_of_utc:
                elapsed.append(slot)
            else:
                future.append(slot)
        return tuple(elapsed), tuple(future)
    if assume_historical_complete:
        return slots, ()
    # Unspecified boundary: never assume closing slots have elapsed.
    return (), ()


def _date_span(start: date, end: date) -> list[date]:
    days: list[date] = []
    current = start
    while current <= end:
        days.append(current)
        current += timedelta(days=1)
    return days


def build_completeness_report(
    observed_by_date: Mapping[date, frozenset[datetime]],
    schedules_by_date: Mapping[date, SessionSchedule],
    session_context: SessionContext | None,
    tz: ZoneInfo,
) -> SessionCompletenessReport:
    """Build an auditable expected-slot completeness report without fabricating bars.

    Boundary semantics (R3):
    - ``AS_OF_UTC`` (``session_complete_as_of_utc`` provided): slots with
      ``bar_end_utc <= as_of`` are elapsed; later slots are ``future_pending_slots``.
    - ``DECLARED_HISTORICAL_COMPLETE`` (``assume_historical_complete=True``): all
      expected slots are treated as elapsed historical obligations.
    - ``UNSPECIFIED`` (neither supplied): closing-slot and missing-session completeness
      are **not** assumed; only opening/interior gaps inside observed ``[min, max]`` are
      surfaced and session/batch status remain ``NOT_ASSESSED``.
    """
    ctx = session_context if session_context is not None else SessionContext()
    authoritative = ctx.is_calendar_authoritative
    cal_status: CalendarValidationStatus = ctx.calendar_validation_status
    complete_as_of = ctx.session_complete_as_of_utc
    boundary_mode = _completeness_boundary_mode(ctx)
    boundary_known = boundary_mode != "UNSPECIFIED"

    observed_dates = sorted(observed_by_date)
    eval_dates: list[date] = []
    seen: set[date] = set()

    if authoritative:
        range_start = ctx.expected_from_date or (observed_dates[0] if observed_dates else None)
        range_end = ctx.expected_to_date or (observed_dates[-1] if observed_dates else None)
        if range_start is not None and range_end is not None and range_start <= range_end:
            for day in _date_span(range_start, range_end):
                if _is_expected_trading_day(day, ctx):
                    eval_dates.append(day)
                    seen.add(day)
    for day in observed_dates:
        if day not in seen:
            eval_dates.append(day)
            seen.add(day)
    eval_dates.sort()

    sessions: list[SessionCompleteness] = []
    missing_trading_dates: list[str] = []

    for day in eval_dates:
        schedule = schedules_by_date.get(day)
        if schedule is None:
            schedule, _ = _resolve_expected_schedule_and_status(day, ctx)
        expected = expected_continuous_slots(day, schedule, tz)
        elapsed, future = _split_elapsed_and_future(
            expected,
            complete_as_of_utc=complete_as_of,
            assume_historical_complete=ctx.assume_historical_complete,
        )
        observed = observed_by_date.get(day, frozenset())
        quarantined = ctx.quarantined_slots_by_date.get(day, ())

        if not observed:
            missing_open: tuple[str, ...] = ()
            if boundary_mode == "AS_OF_UTC" and future:
                if not elapsed:
                    status: SessionStatus = "PRE_OPEN"
                else:
                    # R9: session is still open; only elapsed slots are missing so far.
                    status = "IN_PROGRESS_INCOMPLETE"
                    missing_open = tuple(s.isoformat() for s in elapsed)
            elif authoritative and boundary_known:
                status = "MISSING_SESSION"
                missing_trading_dates.append(day.isoformat())
            else:
                status = "NOT_ASSESSED"
            sessions.append(
                SessionCompleteness(
                    exchange_local_date=day.isoformat(),
                    schedule_id=schedule.schedule_id,
                    schedule_version=schedule.version,
                    expected_slot_count=len(expected),
                    observed_slot_count=0,
                    missing_opening_slots=missing_open,
                    missing_interior_slots=(),
                    missing_closing_slots=(),
                    future_pending_slots=tuple(s.isoformat() for s in future),
                    quarantined_or_unclassified_slots=quarantined,
                    status=status,
                )
            )
            continue

        first_obs = min(observed)
        last_obs = max(observed)
        if boundary_known:
            opening = tuple(s.isoformat() for s in elapsed if s < first_obs and s not in observed)
            interior = tuple(
                s.isoformat() for s in elapsed if first_obs < s < last_obs and s not in observed
            )
            closing = tuple(s.isoformat() for s in elapsed if s > last_obs and s not in observed)
        else:
            # Without a completion boundary, report opening/interior gaps already spanned
            # by observations without assuming unelapsed closing bars are missing.
            opening = tuple(s.isoformat() for s in expected if s < first_obs and s not in observed)
            interior = tuple(
                s.isoformat() for s in expected if first_obs < s < last_obs and s not in observed
            )
            closing = ()
        has_missing = bool(opening or interior or closing)

        if not authoritative or not boundary_known:
            status = "NOT_ASSESSED"
        elif future:
            status = "IN_PROGRESS_INCOMPLETE" if has_missing else "IN_PROGRESS"
        elif has_missing:
            status = "INCOMPLETE"
        else:
            status = "COMPLETE"

        sessions.append(
            SessionCompleteness(
                exchange_local_date=day.isoformat(),
                schedule_id=schedule.schedule_id,
                schedule_version=schedule.version,
                expected_slot_count=len(expected),
                observed_slot_count=len(observed),
                missing_opening_slots=opening,
                missing_interior_slots=interior,
                missing_closing_slots=closing,
                future_pending_slots=tuple(s.isoformat() for s in future),
                quarantined_or_unclassified_slots=quarantined,
                status=status,
            )
        )

    if not authoritative or not boundary_known:
        batch_status: BatchCompletenessStatus = "NOT_ASSESSED"
    elif any(s.status == "MISSING_SESSION" for s in sessions):
        batch_status = "MISSING_SESSIONS"
    elif any(s.status in {"INCOMPLETE", "IN_PROGRESS_INCOMPLETE"} for s in sessions):
        batch_status = "INCOMPLETE"
    elif any(s.status == "IN_PROGRESS" for s in sessions):
        batch_status = "IN_PROGRESS"
    elif any(s.status == "PRE_OPEN" for s in sessions):
        batch_status = "PRE_OPEN"
    elif sessions:
        batch_status = "COMPLETE"
    else:
        batch_status = "NOT_ASSESSED"

    return SessionCompletenessReport(
        status=batch_status,
        calendar_validation_status=cal_status,
        completeness_boundary_mode=boundary_mode,
        expected_from_date=(
            ctx.expected_from_date.isoformat() if ctx.expected_from_date is not None else None
        ),
        expected_to_date=(
            ctx.expected_to_date.isoformat() if ctx.expected_to_date is not None else None
        ),
        session_complete_as_of_utc=(
            complete_as_of.isoformat() if complete_as_of is not None else None
        ),
        missing_trading_dates=tuple(missing_trading_dates),
        sessions=tuple(sessions),
    )
