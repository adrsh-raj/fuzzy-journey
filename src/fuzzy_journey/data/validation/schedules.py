"""Versioned, date-effective NSE cash-equity session schedules (Phase 1 CAS Option A).

Official references:
- Upstox dynamic BOD ``cas_eligible`` announcement:
  https://upstox.com/developer/api-documentation/announcements/closing-auction-session/
- Upstox revised timings notice (pre- and post-2026-12-07 CAS schedules):
  https://upstox.com/announcements/revised-timings/
- NSE Circular NSE/CMTR/77355 (dated 2026-11-06, effective 2026-12-07):
  https://bigul.co/pdf/NSE%20CMTR77355.pdf

All ``*_start`` / ``*_end`` times below use **5-minute bar-start timestamps** in IST
(``Asia/Kolkata``):
- ``09:15..15:25`` covers wall-clock ``09:15-15:30 IST`` (75 bars).
- ``09:15..15:10`` covers wall-clock ``09:15-15:15 IST`` (72 bars).
- ``15:15..15:30`` covers wall-clock ``15:15-15:35 IST`` (4 bar-start slots).
- ``15:30..15:35`` covers wall-clock ``15:30-15:40 IST`` (2 bar-start slots).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, time

SESSION_CLASSIFICATION_VERSION = "1.0"
CAS_REVISED_EFFECTIVE_DATE = date(2026, 12, 7)

SESSION_SCHEDULE_SOURCE_NON_CAS = (
    "NSE cash-equity regular continuous trading session (09:15-15:30 IST; "
    "5m bar-start slots 09:15-15:25)"
)
SESSION_SCHEDULE_SOURCE_LEGACY_CAS = (
    "Upstox revised-timings notice for pre-2026-12-07 CAS schedule "
    "(CTS until 15:15 IST, CAS 15:15-15:35 IST; "
    "https://upstox.com/announcements/revised-timings/)"
)
SESSION_SCHEDULE_SOURCE_REVISED_CAS = (
    "NSE Circular NSE/CMTR/77355 (2026-11-06) effective 2026-12-07 "
    "(CTS until 15:30 IST, CAS 15:30-15:40 IST; "
    "https://upstox.com/announcements/revised-timings/ and "
    "https://upstox.com/developer/api-documentation/announcements/closing-auction-session/)"
)
SESSION_SCHEDULE_SOURCE_SPECIAL = (
    "Caller-supplied ExchangeCalendar.special_sessions override (explicit single window)"
)

SESSION_CLASS_CONTINUOUS = "continuous"
SESSION_CLASS_CLOSING_AUCTION = "closing_auction"
SESSION_CLASS_UNCLASSIFIED_EXTENDED = "unclassified_extended"


@dataclass(frozen=True)
class SessionSchedule:
    """Immutable date-effective session schedule for one NSE cash-equity trading date."""

    schedule_id: str
    version: str
    effective_from: date | None
    effective_to: date | None
    source: str
    cas_applicability: str  # "non_cas", "cas_eligible", "unknown", or "special_override"
    continuous_start: time
    continuous_end: time
    closing_auction_start: time | None = None
    closing_auction_end: time | None = None
    closing_auction_wall_window: str | None = None

    def to_dict(self) -> dict[str, object]:
        """Serialize to a JSON-compatible dictionary."""
        return {
            "schedule_id": self.schedule_id,
            "version": self.version,
            "effective_from": self.effective_from.isoformat() if self.effective_from else None,
            "effective_to": self.effective_to.isoformat() if self.effective_to else None,
            "source": self.source,
            "cas_applicability": self.cas_applicability,
            "continuous_start": self.continuous_start.isoformat(timespec="minutes"),
            "continuous_end": self.continuous_end.isoformat(timespec="minutes"),
            "closing_auction_start": (
                self.closing_auction_start.isoformat(timespec="minutes")
                if self.closing_auction_start
                else None
            ),
            "closing_auction_end": (
                self.closing_auction_end.isoformat(timespec="minutes")
                if self.closing_auction_end
                else None
            ),
            "closing_auction_wall_window": self.closing_auction_wall_window,
        }


NSE_EQ_NON_CAS_V1 = SessionSchedule(
    schedule_id="nse_eq_non_cas_v1",
    version=SESSION_CLASSIFICATION_VERSION,
    effective_from=None,
    effective_to=None,
    source=SESSION_SCHEDULE_SOURCE_NON_CAS,
    cas_applicability="non_cas",
    continuous_start=time(9, 15),
    continuous_end=time(15, 25),
)

NSE_EQ_CAS_PRE_2026_12_07_V1 = SessionSchedule(
    schedule_id="nse_eq_cas_pre_2026_12_07_v1",
    version=SESSION_CLASSIFICATION_VERSION,
    effective_from=None,
    effective_to=date(2026, 12, 6),
    source=SESSION_SCHEDULE_SOURCE_LEGACY_CAS,
    cas_applicability="cas_eligible",
    continuous_start=time(9, 15),
    continuous_end=time(15, 10),
    closing_auction_start=time(15, 15),
    closing_auction_end=time(15, 30),
    closing_auction_wall_window="15:15-15:35 IST",
)

NSE_EQ_CAS_FROM_2026_12_07_V1 = SessionSchedule(
    schedule_id="nse_eq_cas_from_2026_12_07_v1",
    version=SESSION_CLASSIFICATION_VERSION,
    effective_from=CAS_REVISED_EFFECTIVE_DATE,
    effective_to=None,
    source=SESSION_SCHEDULE_SOURCE_REVISED_CAS,
    cas_applicability="cas_eligible",
    continuous_start=time(9, 15),
    continuous_end=time(15, 25),
    closing_auction_start=time(15, 30),
    closing_auction_end=time(15, 35),
    closing_auction_wall_window="15:30-15:40 IST",
)

NSE_EQ_UNKNOWN_CAS_V1 = SessionSchedule(
    schedule_id="nse_eq_unknown_cas_v1",
    version=SESSION_CLASSIFICATION_VERSION,
    effective_from=None,
    effective_to=None,
    source=(
        f"{SESSION_SCHEDULE_SOURCE_NON_CAS}; "
        "CAS eligibility unknown/unconfirmed (15:30+ bars are not classified as closing_auction)"
    ),
    cas_applicability="unknown",
    continuous_start=time(9, 15),
    continuous_end=time(15, 25),
)


@dataclass(frozen=True)
class ResolvedDaySchedule:
    """Resolved schedule and historical CAS-eligibility assessment for one date."""

    schedule: SessionSchedule
    eligibility_status: str  # "CONFIRMED_ELIGIBLE", "CONFIRMED_NOT_ELIGIBLE", or "NOT_ASSESSED"


def resolve_session_schedule(
    trading_date: date,
    *,
    cas_eligible: bool | None,
    cas_eligible_as_of_date: date | None = None,
    historical_cas_eligibility_confirmed: bool = False,
    special_session_bounds: tuple[time, time] | None = None,
    continuous_start_override: time | None = None,
    continuous_end_override: time | None = None,
) -> ResolvedDaySchedule:
    """Resolve the applicable versioned session schedule and eligibility status.

    Rules:
    - Explicit ``special_session_bounds`` take precedence as a single continuous
      window (no CAS inferred on exceptional sessions unless modeled separately).
    - ``cas_eligible is None`` (missing or malformed in BOD JSON) NEVER enables
      the ``closing_auction`` window: ``15:30+`` remains ``unclassified_extended``
      and eligibility is marked ``NOT_ASSESSED``.
    - ``cas_eligible is False`` uses ``nse_eq_non_cas_v1`` (``09:15-15:25``);
      eligibility is ``CONFIRMED_NOT_ELIGIBLE`` only when confirmed historically
      or when ``cas_eligible_as_of_date == trading_date``, otherwise ``NOT_ASSESSED``.
    - ``cas_eligible is True`` selects ``nse_eq_cas_pre_2026_12_07_v1`` for dates
      before ``2026-12-07`` and ``nse_eq_cas_from_2026_12_07_v1`` on/after
      ``2026-12-07``; eligibility is ``CONFIRMED_ELIGIBLE`` only when confirmed
      historically or when ``cas_eligible_as_of_date == trading_date``, otherwise
      ``NOT_ASSESSED`` (so today's BOD snapshot is never silently assumed to prove
      historical eligibility).
    """
    if special_session_bounds is not None:
        start, end = special_session_bounds
        return ResolvedDaySchedule(
            schedule=SessionSchedule(
                schedule_id="special_session_override_v1",
                version=SESSION_CLASSIFICATION_VERSION,
                effective_from=trading_date,
                effective_to=trading_date,
                source=SESSION_SCHEDULE_SOURCE_SPECIAL,
                cas_applicability="special_override",
                continuous_start=start,
                continuous_end=end,
            ),
            eligibility_status="NOT_ASSESSED"
            if cas_eligible is None
            else (
                "CONFIRMED_ELIGIBLE"
                if (
                    cas_eligible
                    and (
                        historical_cas_eligibility_confirmed
                        or cas_eligible_as_of_date == trading_date
                    )
                )
                else (
                    "CONFIRMED_NOT_ELIGIBLE"
                    if (
                        not cas_eligible
                        and (
                            historical_cas_eligibility_confirmed
                            or cas_eligible_as_of_date == trading_date
                        )
                    )
                    else "NOT_ASSESSED"
                )
            ),
        )

    date_confirmed = historical_cas_eligibility_confirmed or (
        cas_eligible_as_of_date is not None and cas_eligible_as_of_date == trading_date
    )

    if cas_eligible is None:
        base = NSE_EQ_UNKNOWN_CAS_V1
        status = "NOT_ASSESSED"
    elif cas_eligible:
        base = (
            NSE_EQ_CAS_PRE_2026_12_07_V1
            if trading_date < CAS_REVISED_EFFECTIVE_DATE
            else NSE_EQ_CAS_FROM_2026_12_07_V1
        )
        status = "CONFIRMED_ELIGIBLE" if date_confirmed else "NOT_ASSESSED"
    else:
        base = NSE_EQ_NON_CAS_V1
        status = "CONFIRMED_NOT_ELIGIBLE" if date_confirmed else "NOT_ASSESSED"

    if continuous_start_override is not None or continuous_end_override is not None:
        base = SessionSchedule(
            schedule_id=base.schedule_id,
            version=base.version,
            effective_from=base.effective_from,
            effective_to=base.effective_to,
            source=base.source,
            cas_applicability=base.cas_applicability,
            continuous_start=(
                continuous_start_override
                if continuous_start_override is not None
                else base.continuous_start
            ),
            continuous_end=(
                continuous_end_override
                if continuous_end_override is not None
                else base.continuous_end
            ),
            closing_auction_start=base.closing_auction_start,
            closing_auction_end=base.closing_auction_end,
            closing_auction_wall_window=base.closing_auction_wall_window,
        )

    return ResolvedDaySchedule(schedule=base, eligibility_status=status)


def classify_bar_time(bar_time: time, schedule: SessionSchedule) -> str:
    """Classify a single IST bar-start time against a resolved ``SessionSchedule``."""
    if schedule.continuous_start <= bar_time <= schedule.continuous_end:
        return SESSION_CLASS_CONTINUOUS
    if (
        schedule.closing_auction_start is not None
        and schedule.closing_auction_end is not None
        and schedule.closing_auction_start <= bar_time <= schedule.closing_auction_end
    ):
        return SESSION_CLASS_CLOSING_AUCTION
    return SESSION_CLASS_UNCLASSIFIED_EXTENDED
