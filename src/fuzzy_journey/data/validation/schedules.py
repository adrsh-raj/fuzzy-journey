"""Versioned, date-effective NSE cash-equity session schedules (Phase 1 CAS Option A v2).

Official references:
- Upstox dynamic BOD ``cas_eligible`` announcement (effective ``2026-08-03``):
  https://upstox.com/developer/api-documentation/announcements/closing-auction-session/
- Upstox revised timings notice (pre- and post-``2026-12-07`` CAS schedules):
  https://upstox.com/announcements/revised-timings/
- NSE Circular NSE/CMTR/77355 (dated ``2026-11-06``, effective ``2026-12-07``):
  https://bigul.co/pdf/NSE%20CMTR77355.pdf

All ``*_start`` / ``*_end`` times below use **5-minute bar-start timestamps** in IST
(``Asia/Kolkata``):
- ``09:15..15:25`` covers wall-clock ``09:15-15:30 IST`` (75 bars).
- ``09:15..15:10`` covers wall-clock ``09:15-15:15 IST`` (72 bars).
- ``15:15..15:30`` covers wall-clock ``15:15-15:35 IST`` (4 bar-start slots).
- ``15:30..15:35`` covers wall-clock ``15:30-15:40 IST`` (2 bar-start slots).

Historical honesty rule (v2):
- Before ``2026-08-03``, CAS did not exist for any NSE cash equity; all dates
  use ``nse_eq_pre_cas_v2`` (``09:15..15:25``, ``NOT_APPLICABLE``).
- On or after ``2026-08-03``, a definitive CAS or non-CAS schedule is selected
  **only** when eligibility is confirmed for that specific trading date
  (``historical_cas_eligibility_confirmed=True`` or
  ``cas_eligible_as_of_date == trading_date`` with a known boolean flag).
- Otherwise (missing/malformed ``cas_eligible``, or a BOD snapshot from a
  different date without historical confirmation), an unconfirmed schedule is
  selected: only the unambiguous guaranteed-continuous window is classified as
  ``continuous``, while the differing window (``15:15..15:30`` for
  ``2026-08-03..2026-12-06``, ``15:30..15:35`` for ``>= 2026-12-07``) is left
  in ``unclassified_extended`` and marked ``ambiguous_cas_window`` /
  ``NOT_ASSESSED`` — never asserted as confirmed ``continuous`` or
  ``closing_auction``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, time

SESSION_CLASSIFICATION_VERSION = "2.0"
CAS_INITIAL_EFFECTIVE_DATE = date(2026, 8, 3)
CAS_REVISED_EFFECTIVE_DATE = date(2026, 12, 7)

SESSION_SCHEDULE_SOURCE_PRE_CAS = (
    "NSE cash-equity regular continuous trading session prior to CAS launch on 2026-08-03 "
    "(09:15-15:30 IST; 5m bar-start slots 09:15-15:25; "
    "https://upstox.com/developer/api-documentation/announcements/closing-auction-session/)"
)
SESSION_SCHEDULE_SOURCE_NON_CAS = (
    "NSE cash-equity regular continuous trading session for confirmed non-CAS equities "
    "(09:15-15:30 IST; 5m bar-start slots 09:15-15:25)"
)
SESSION_SCHEDULE_SOURCE_LEGACY_CAS = (
    "Upstox CAS notice and revised-timings notice for 2026-08-03 through 2026-12-06 "
    "(CTS until 15:15 IST, CAS 15:15-15:35 IST; "
    "https://upstox.com/developer/api-documentation/announcements/closing-auction-session/ and "
    "https://upstox.com/announcements/revised-timings/)"
)
SESSION_SCHEDULE_SOURCE_REVISED_CAS = (
    "NSE Circular NSE/CMTR/77355 (2026-11-06) effective 2026-12-07 "
    "(CTS until 15:30 IST, CAS 15:30-15:40 IST; "
    "https://upstox.com/announcements/revised-timings/ and "
    "https://upstox.com/developer/api-documentation/announcements/closing-auction-session/)"
)
SESSION_SCHEDULE_SOURCE_UNCONFIRMED_LEGACY = (
    "Conservative unconfirmed schedule for 2026-08-03 through 2026-12-06 "
    "(historical CAS eligibility NOT_ASSESSED; 09:15-15:10 IST guaranteed continuous; "
    "15:15-15:30 bar-start window held in unclassified_extended)"
)
SESSION_SCHEDULE_SOURCE_UNCONFIRMED_REVISED = (
    "Conservative unconfirmed schedule effective 2026-12-07 "
    "(historical CAS eligibility NOT_ASSESSED; 09:15-15:25 IST guaranteed continuous; "
    "15:30-15:35 bar-start window held in unclassified_extended)"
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
    cas_applicability: str  # "pre_cas"|"non_cas"|"cas_eligible"|"unconfirmed"|"special_override"
    continuous_start: time
    continuous_end: time
    closing_auction_start: time | None = None
    closing_auction_end: time | None = None
    closing_auction_wall_window: str | None = None
    ambiguous_window_start: time | None = None
    ambiguous_window_end: time | None = None
    ambiguous_wall_window: str | None = None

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
            "ambiguous_window_start": (
                self.ambiguous_window_start.isoformat(timespec="minutes")
                if self.ambiguous_window_start
                else None
            ),
            "ambiguous_window_end": (
                self.ambiguous_window_end.isoformat(timespec="minutes")
                if self.ambiguous_window_end
                else None
            ),
            "ambiguous_wall_window": self.ambiguous_wall_window,
        }


NSE_EQ_PRE_CAS_V2 = SessionSchedule(
    schedule_id="nse_eq_pre_cas_v2",
    version=SESSION_CLASSIFICATION_VERSION,
    effective_from=None,
    effective_to=date(2026, 8, 2),
    source=SESSION_SCHEDULE_SOURCE_PRE_CAS,
    cas_applicability="pre_cas",
    continuous_start=time(9, 15),
    continuous_end=time(15, 25),
)

NSE_EQ_NON_CAS_V1 = SessionSchedule(
    schedule_id="nse_eq_non_cas_v2",
    version=SESSION_CLASSIFICATION_VERSION,
    effective_from=CAS_INITIAL_EFFECTIVE_DATE,
    effective_to=None,
    source=SESSION_SCHEDULE_SOURCE_NON_CAS,
    cas_applicability="non_cas",
    continuous_start=time(9, 15),
    continuous_end=time(15, 25),
)

NSE_EQ_CAS_PRE_2026_12_07_V1 = SessionSchedule(
    schedule_id="nse_eq_cas_2026_08_03_to_2026_12_06_v2",
    version=SESSION_CLASSIFICATION_VERSION,
    effective_from=CAS_INITIAL_EFFECTIVE_DATE,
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
    schedule_id="nse_eq_cas_from_2026_12_07_v2",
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

NSE_EQ_UNCONFIRMED_CAS_LEGACY_V2 = SessionSchedule(
    schedule_id="nse_eq_unconfirmed_cas_2026_08_03_to_2026_12_06_v2",
    version=SESSION_CLASSIFICATION_VERSION,
    effective_from=CAS_INITIAL_EFFECTIVE_DATE,
    effective_to=date(2026, 12, 6),
    source=SESSION_SCHEDULE_SOURCE_UNCONFIRMED_LEGACY,
    cas_applicability="unconfirmed",
    continuous_start=time(9, 15),
    continuous_end=time(15, 10),
    ambiguous_window_start=time(15, 15),
    ambiguous_window_end=time(15, 30),
    ambiguous_wall_window="15:15-15:35 IST",
)

NSE_EQ_UNCONFIRMED_CAS_REVISED_V2 = SessionSchedule(
    schedule_id="nse_eq_unconfirmed_cas_from_2026_12_07_v2",
    version=SESSION_CLASSIFICATION_VERSION,
    effective_from=CAS_REVISED_EFFECTIVE_DATE,
    effective_to=None,
    source=SESSION_SCHEDULE_SOURCE_UNCONFIRMED_REVISED,
    cas_applicability="unconfirmed",
    continuous_start=time(9, 15),
    continuous_end=time(15, 25),
    ambiguous_window_start=time(15, 30),
    ambiguous_window_end=time(15, 35),
    ambiguous_wall_window="15:30-15:40 IST",
)


@dataclass(frozen=True)
class ResolvedDaySchedule:
    """Resolved schedule and historical CAS-eligibility assessment for one date."""

    schedule: SessionSchedule
    # "NOT_APPLICABLE" (< 2026-08-03), "CONFIRMED_ELIGIBLE", "CONFIRMED_NOT_ELIGIBLE",
    # or "NOT_ASSESSED".
    eligibility_status: str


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
    - Before ``2026-08-03`` (``CAS_INITIAL_EFFECTIVE_DATE``), CAS did not exist:
      always returns ``NSE_EQ_PRE_CAS_V2`` with ``NOT_APPLICABLE``.
    - From ``2026-08-03`` onward, a definitive CAS or non-CAS schedule is used
      **only** when ``cas_eligible`` is a boolean AND eligibility is established
      for ``trading_date`` (``historical_cas_eligibility_confirmed=True`` or
      ``cas_eligible_as_of_date == trading_date``).
    - Otherwise (``cas_eligible is None`` OR snapshot date differs from
      ``trading_date`` without historical confirmation), returns the conservative
      unconfirmed schedule where only the guaranteed-continuous window is
      ``continuous`` and the differing window is held in
      ``unclassified_extended`` (never asserted as ``continuous`` or
      ``closing_auction``), with ``eligibility_status="NOT_ASSESSED"``.
    """
    if special_session_bounds is not None:
        start, end = special_session_bounds
        if trading_date < CAS_INITIAL_EFFECTIVE_DATE:
            special_status = "NOT_APPLICABLE"
        elif cas_eligible is None:
            special_status = "NOT_ASSESSED"
        elif historical_cas_eligibility_confirmed or cas_eligible_as_of_date == trading_date:
            special_status = "CONFIRMED_ELIGIBLE" if cas_eligible else "CONFIRMED_NOT_ELIGIBLE"
        else:
            special_status = "NOT_ASSESSED"
        return ResolvedDaySchedule(
            schedule=SessionSchedule(
                schedule_id="special_session_override_v2",
                version=SESSION_CLASSIFICATION_VERSION,
                effective_from=trading_date,
                effective_to=trading_date,
                source=SESSION_SCHEDULE_SOURCE_SPECIAL,
                cas_applicability="special_override",
                continuous_start=start,
                continuous_end=end,
            ),
            eligibility_status=special_status,
        )

    if trading_date < CAS_INITIAL_EFFECTIVE_DATE:
        base = NSE_EQ_PRE_CAS_V2
        status = "NOT_APPLICABLE"
    else:
        date_confirmed = cas_eligible is not None and (
            historical_cas_eligibility_confirmed
            or (cas_eligible_as_of_date is not None and cas_eligible_as_of_date == trading_date)
        )
        if not date_confirmed:
            base = (
                NSE_EQ_UNCONFIRMED_CAS_LEGACY_V2
                if trading_date < CAS_REVISED_EFFECTIVE_DATE
                else NSE_EQ_UNCONFIRMED_CAS_REVISED_V2
            )
            status = "NOT_ASSESSED"
        elif cas_eligible:
            base = (
                NSE_EQ_CAS_PRE_2026_12_07_V1
                if trading_date < CAS_REVISED_EFFECTIVE_DATE
                else NSE_EQ_CAS_FROM_2026_12_07_V1
            )
            status = "CONFIRMED_ELIGIBLE"
        else:
            base = NSE_EQ_NON_CAS_V1
            status = "CONFIRMED_NOT_ELIGIBLE"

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
            ambiguous_window_start=base.ambiguous_window_start,
            ambiguous_window_end=base.ambiguous_window_end,
            ambiguous_wall_window=base.ambiguous_wall_window,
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


def is_ambiguous_cas_window_time(bar_time: time, schedule: SessionSchedule) -> bool:
    """Return True when ``bar_time`` falls in an unconfirmed CAS-vs-non-CAS window."""
    return (
        schedule.ambiguous_window_start is not None
        and schedule.ambiguous_window_end is not None
        and schedule.ambiguous_window_start <= bar_time <= schedule.ambiguous_window_end
    )


NIFTY50_INDEX_SESSION_SCHEDULE_VERSION = "1.0"
NIFTY50_INDEX_PRE_CAS_SCHEDULE_ID = "nse_index_nifty50_pre_cas_v1"
NIFTY50_INDEX_CAS_LEGACY_SCHEDULE_ID = "nse_index_nifty50_cas_legacy_v1"
NIFTY50_INDEX_CAS_REVISED_SCHEDULE_ID = "nse_index_nifty50_cas_revised_v1"


def resolve_index_session_schedule(
    trading_date: date,
    *,
    special_session_bounds: tuple[time, time] | None = None,
) -> SessionSchedule:
    """Resolve the explicit session schedule for ``NSE_INDEX|Nifty 50``.

    Index series do not have stock-level CAS eligibility flags, tick sizes, or
    closing-auction volume semantics. Observed Upstox V3 bars on ``2027-01-01``
    (post-``2026-12-07`` CAS 2.0) span ``09:15..15:35 IST`` (77 bars), matching
    the extended cash-market window through ``15:40 IST``; pre-CAS dates span
    ``09:15..15:25 IST`` (75 bars).
    """
    if special_session_bounds is not None:
        start, end = special_session_bounds
        return SessionSchedule(
            schedule_id="nse_index_nifty50_special_override_v1",
            version=NIFTY50_INDEX_SESSION_SCHEDULE_VERSION,
            effective_from=trading_date,
            effective_to=trading_date,
            source="Calendar special session override for NSE_INDEX|Nifty 50",
            cas_applicability="special_override",
            continuous_start=start,
            continuous_end=end,
        )
    if trading_date < CAS_INITIAL_EFFECTIVE_DATE:
        return SessionSchedule(
            schedule_id=NIFTY50_INDEX_PRE_CAS_SCHEDULE_ID,
            version=NIFTY50_INDEX_SESSION_SCHEDULE_VERSION,
            effective_from=None,
            effective_to=date(2026, 8, 2),
            source="NSE regular Capital Market hours for Nifty 50 index (09:15-15:30 IST)",
            cas_applicability="pre_cas",
            continuous_start=time(9, 15),
            continuous_end=time(15, 25),
        )
    if trading_date < CAS_REVISED_EFFECTIVE_DATE:
        return SessionSchedule(
            schedule_id=NIFTY50_INDEX_CAS_LEGACY_SCHEDULE_ID,
            version=NIFTY50_INDEX_SESSION_SCHEDULE_VERSION,
            effective_from=CAS_INITIAL_EFFECTIVE_DATE,
            effective_to=date(2026, 12, 6),
            source=(
                "Nifty 50 index hours during CAS 1.0 window (2026-08-03..2026-12-06); "
                "core 09:15-15:25 IST continuous, extended 15:30 bar-start observed "
                "where applicable"
            ),
            cas_applicability="unconfirmed",
            continuous_start=time(9, 15),
            continuous_end=time(15, 25),
            ambiguous_window_start=time(15, 30),
            ambiguous_window_end=time(15, 30),
            ambiguous_wall_window="15:30-15:35 IST",
        )
    return SessionSchedule(
        schedule_id=NIFTY50_INDEX_CAS_REVISED_SCHEDULE_ID,
        version=NIFTY50_INDEX_SESSION_SCHEDULE_VERSION,
        effective_from=CAS_REVISED_EFFECTIVE_DATE,
        effective_to=None,
        source=(
            "Nifty 50 index hours under NSE/CMTR/77355 CAS 2.0 (verified on 2027-01-01 "
            "Upstox V3 response: 77 5m bars 09:15..15:35 IST; volume/OI not applicable)"
        ),
        cas_applicability="unconfirmed",
        continuous_start=time(9, 15),
        continuous_end=time(15, 35),
    )
