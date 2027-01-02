"""Offline unit tests for Problem C versioned NSE trading calendars and snapshots."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from fuzzy_journey.data.validation import (
    CalendarDayRule,
    CalendarDayType,
    CalendarError,
    CalendarSourceRef,
    ScheduleWindowRef,
    TradingCalendarSnapshot,
    load_calendar_snapshot,
    load_exchange_calendar_json,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
IST = ZoneInfo("Asia/Kolkata")
SYNTH_SHA = "1" * 64


def _synth_source(
    *,
    source_id: str = "synth_src",
    sha256: str | None = SYNTH_SHA,
    review_status: str = "verified",
    covered_from: date = date(2026, 1, 1),
    covered_to: date = date(2026, 12, 31),
) -> CalendarSourceRef:
    return CalendarSourceRef(
        source_id=source_id,
        source_url="https://example.invalid/synthetic-calendar",
        title="Synthetic test fixture (NOT an official NSE circular)",
        circular_ref="SYNTH/TEST/001",
        published_on=date(2025, 12, 1),
        retrieved_at_utc="2027-01-01T00:00:00+00:00",
        covered_from=covered_from,
        covered_to=covered_to,
        exchange_segment="Capital Market",
        timezone="Asia/Kolkata",
        sha256=sha256,
        review_status=review_status,
    )


@pytest.mark.unit
def test_committed_2026_and_2027_official_snapshots_load_and_stay_fail_closed() -> None:
    snap_2026 = load_calendar_snapshot(
        REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2026_v1.json"
    )
    snap_2027 = load_calendar_snapshot(
        REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2027_v1_partial.json"
    )

    assert snap_2026.calendar_complete is False
    assert snap_2027.calendar_complete is False
    # Election holiday added by NSE/CMTR/72260 (2026-01-12).
    jan15 = snap_2026.resolve_day(date(2026, 1, 15))
    assert jan15.day_type == CalendarDayType.EXCEPTIONAL_CLOSURE.value
    assert jan15.is_trading_day is False
    assert jan15.continuous_slots_ist == ()

    # Union Budget Sunday special session (NSE/CMTR/72349): 09:15..15:25 -> 75 bars.
    feb01 = snap_2026.resolve_day(date(2026, 2, 1))
    assert feb01.day_type == CalendarDayType.SPECIAL_SESSION.value
    assert feb01.is_trading_day is True
    assert len(feb01.continuous_slots_ist) == 75
    assert feb01.continuous_slots_ist[0].time() == time(9, 15)
    assert feb01.continuous_slots_ist[-1].time() == time(15, 25)

    # Diwali Muhurat Sunday 2026-11-08 (NSE/CMTR/76941) — CAS vs non-CAS vs unconfirmed.
    muh_cas = snap_2026.resolve_day(
        date(2026, 11, 8),
        cas_eligible=True,
        cas_eligible_as_of_date=date(2026, 11, 8),
    )
    assert muh_cas.day_type == CalendarDayType.MUHURAT_SESSION.value
    assert muh_cas.eligibility_status == "CONFIRMED_ELIGIBLE"
    assert muh_cas.continuous_slots_ist[0].time() == time(14, 20)
    assert muh_cas.continuous_slots_ist[-1].time() == time(15, 10)
    assert muh_cas.closing_auction_slots_ist[0].time() == time(15, 15)
    assert muh_cas.closing_auction_slots_ist[-1].time() == time(15, 30)

    muh_non_cas = snap_2026.resolve_day(
        date(2026, 11, 8),
        cas_eligible=False,
        cas_eligible_as_of_date=date(2026, 11, 8),
    )
    assert muh_non_cas.eligibility_status == "CONFIRMED_NOT_ELIGIBLE"
    assert muh_non_cas.continuous_slots_ist[-1].time() == time(15, 25)
    assert muh_non_cas.closing_auction_slots_ist == ()

    muh_unconfirmed = snap_2026.resolve_day(date(2026, 11, 8))
    assert muh_unconfirmed.eligibility_status == "NOT_ASSESSED"
    assert muh_unconfirmed.continuous_slots_ist[-1].time() == time(15, 10)
    assert muh_unconfirmed.closing_auction_slots_ist == ()

    # Pending 2027-10-29 Diwali Laxmi Pujan MUST stay closed/blocked and unverified.
    diwali_2027 = snap_2027.resolve_day(date(2027, 10, 29))
    assert diwali_2027.day_type == CalendarDayType.PENDING_SESSION.value
    assert diwali_2027.is_trading_day is False
    assert diwali_2027.is_verified is False
    assert diwali_2027.continuous_slots_ist == ()
    ok_2027, reason_2027 = snap_2027.is_complete_for_range(date(2027, 10, 28), date(2027, 10, 30))
    assert ok_2027 is False
    assert "PENDING_SESSION_DATES" in reason_2027

    # Backward compatibility: legacy flat JSON still loads unchanged.
    legacy = load_exchange_calendar_json(
        REPO_ROOT / "configs" / "nse_equity_calendar_2027_partial.json"
    )
    assert legacy.calendar_complete is False
    assert date(2027, 10, 29) in legacy.holidays

    # Snapshot to_exchange_calendar keeps pending dates blocked and incomplete.
    bridged = snap_2027.to_exchange_calendar()
    assert bridged.calendar_complete is False
    assert date(2027, 10, 29) in bridged.holidays


@pytest.mark.unit
def test_complete_flag_rejected_without_provenance_or_with_pending_session() -> None:
    # Missing source provenance
    with pytest.raises(CalendarError, match="at least one source"):
        TradingCalendarSnapshot(
            exchange="NSE",
            segment="NSE_EQ",
            calendar_version="synth_v1",
            snapshot_id="synth_no_src",
            coverage_start=date(2026, 7, 1),
            coverage_end=date(2026, 7, 3),
            timezone="Asia/Kolkata",
            sources=(),
            calendar_complete=True,
        )

    # Source lacking SHA-256 checksum
    with pytest.raises(CalendarError, match="SHA-256"):
        TradingCalendarSnapshot(
            exchange="NSE",
            segment="NSE_EQ",
            calendar_version="synth_v1",
            snapshot_id="synth_no_sha",
            coverage_start=date(2026, 7, 1),
            coverage_end=date(2026, 7, 3),
            timezone="Asia/Kolkata",
            sources=(_synth_source(sha256=None),),
            calendar_complete=True,
        )

    # Pending session blocks calendar_complete=True
    with pytest.raises(CalendarError, match="pending_dates"):
        TradingCalendarSnapshot(
            exchange="NSE",
            segment="NSE_EQ",
            calendar_version="synth_v1",
            snapshot_id="synth_pending",
            coverage_start=date(2026, 7, 1),
            coverage_end=date(2026, 7, 3),
            timezone="Asia/Kolkata",
            sources=(_synth_source(),),
            pending_dates=frozenset({date(2026, 7, 2)}),
            calendar_complete=True,
        )

    # Unverified rule blocks calendar_complete=True
    with pytest.raises(CalendarError, match="unverified"):
        TradingCalendarSnapshot(
            exchange="NSE",
            segment="NSE_EQ",
            calendar_version="synth_v1",
            snapshot_id="synth_unverified_rule",
            coverage_start=date(2026, 7, 1),
            coverage_end=date(2026, 7, 3),
            timezone="Asia/Kolkata",
            sources=(_synth_source(),),
            day_rules={
                date(2026, 7, 2): CalendarDayRule(
                    trading_date=date(2026, 7, 2),
                    day_type=CalendarDayType.SHORTENED_SESSION.value,
                    reason="Synthetic unverified shortened session",
                    source_refs=("synth_src",),
                    continuous_start=time(9, 15),
                    continuous_end=time(12, 0),
                    is_verified=False,
                )
            },
            calendar_complete=True,
        )


@pytest.mark.unit
def test_shortened_session_weekend_rule_coverage_bounds_and_version_change() -> None:
    src = _synth_source(covered_from=date(2026, 7, 1), covered_to=date(2026, 7, 10))
    v1 = TradingCalendarSnapshot(
        exchange="NSE",
        segment="NSE_EQ",
        calendar_version="synth_v1",
        snapshot_id="synth_v1",
        coverage_start=date(2026, 7, 1),
        coverage_end=date(2026, 7, 10),
        timezone="Asia/Kolkata",
        sources=(src,),
        schedule_windows=(
            ScheduleWindowRef(
                schedule_id="nse_regular_synth_v1",
                version="2.0",
                effective_from=date(2026, 7, 1),
                effective_to=date(2026, 7, 10),
                source_refs=("synth_src",),
                continuous_start=time(9, 15),
                continuous_end=time(15, 25),
            ),
        ),
        day_rules={
            date(2026, 7, 4): CalendarDayRule(  # Saturday special session (synthetic)
                trading_date=date(2026, 7, 4),
                day_type=CalendarDayType.SHORTENED_SESSION.value,
                reason="Synthetic Saturday shortened session",
                source_refs=("synth_src",),
                continuous_start=time(10, 0),
                continuous_end=time(10, 55),
                is_verified=True,
            ),
            date(2026, 7, 6): CalendarDayRule(
                trading_date=date(2026, 7, 6),
                day_type=CalendarDayType.TIMING_CHANGE.value,
                reason="Synthetic timing change",
                source_refs=("synth_src",),
                continuous_start=time(9, 30),
                continuous_end=time(15, 0),
                is_verified=True,
            ),
        },
        calendar_complete=True,
        review_status="verified_complete",
    )

    # Regular weekday -> 75 bars (09:15..15:25 IST; UTC 03:45..09:55).
    reg = v1.resolve_day(date(2026, 7, 1))
    assert reg.day_type == CalendarDayType.REGULAR_TRADING_DAY.value
    assert len(reg.continuous_slots_ist) == 75
    assert reg.continuous_slots_ist[0].astimezone(UTC) == datetime(2026, 7, 1, 3, 45, tzinfo=UTC)

    # Unsourced Sunday stays closed.
    sun = v1.resolve_day(date(2026, 7, 5))
    assert sun.is_trading_day is False
    assert sun.continuous_slots_ist == ()

    # Sourced Saturday shortened session emits exact 12 bars inside [10:00, 10:55] only.
    sat = v1.resolve_day(date(2026, 7, 4))
    assert sat.is_trading_day is True
    assert len(sat.continuous_slots_ist) == 12
    assert all(time(10, 0) <= s.time() <= time(10, 55) for s in sat.continuous_slots_ist)

    # Outside snapshot coverage boundary fails closed.
    outside = v1.resolve_day(date(2026, 7, 11))
    assert outside.is_verified is False
    ok_out, reason_out = v1.is_complete_for_range(date(2026, 7, 10), date(2026, 7, 11))
    assert ok_out is False
    assert "OUTSIDE_CALENDAR_COVERAGE" in reason_out

    # Versioned update creates a distinct snapshot without mutating v1.
    v2 = TradingCalendarSnapshot(
        exchange="NSE",
        segment="NSE_EQ",
        calendar_version="synth_v2",
        snapshot_id="synth_v2",
        coverage_start=date(2026, 7, 1),
        coverage_end=date(2026, 7, 10),
        timezone="Asia/Kolkata",
        sources=(src,),
        schedule_windows=(
            ScheduleWindowRef(
                schedule_id="nse_regular_synth_v2",
                version="2.1",
                effective_from=date(2026, 7, 1),
                effective_to=date(2026, 7, 10),
                source_refs=("synth_src",),
                continuous_start=time(9, 15),
                continuous_end=time(15, 25),
            ),
        ),
        day_rules={
            date(2026, 7, 6): CalendarDayRule(
                trading_date=date(2026, 7, 6),
                day_type=CalendarDayType.EXCHANGE_HOLIDAY.value,
                reason="Synthetic revised closure",
                source_refs=("synth_src",),
                is_verified=True,
            ),
        },
        calendar_complete=True,
        review_status="verified_complete",
        supersedes_version="synth_v1",
    )
    assert v1.resolve_day(date(2026, 7, 6)).is_trading_day is True
    assert v2.resolve_day(date(2026, 7, 6)).is_trading_day is False
    assert json.dumps(v1.to_dict(), sort_keys=True) == json.dumps(v1.to_dict(), sort_keys=True)


@pytest.mark.unit
def test_complete_calendar_requires_source_coverage_for_claimed_range() -> None:
    with pytest.raises(CalendarError, match="source coverage"):
        TradingCalendarSnapshot(
            exchange="NSE",
            segment="NSE_EQ",
            calendar_version="synth_source_gap",
            snapshot_id="synth_source_gap",
            coverage_start=date(2026, 7, 1),
            coverage_end=date(2026, 7, 3),
            timezone="Asia/Kolkata",
            sources=(
                _synth_source(
                    covered_from=date(2026, 7, 2),
                    covered_to=date(2026, 7, 3),
                ),
            ),
            schedule_windows=(
                ScheduleWindowRef(
                    schedule_id="synth_schedule",
                    version="2.0",
                    effective_from=date(2026, 7, 1),
                    effective_to=date(2026, 7, 3),
                    source_refs=("synth_src",),
                    continuous_start=time(9, 15),
                    continuous_end=time(15, 25),
                ),
            ),
            calendar_complete=True,
        )


@pytest.mark.unit
def test_calendar_rejects_overlapping_schedule_windows() -> None:
    with pytest.raises(CalendarError, match="overlap"):
        TradingCalendarSnapshot(
            exchange="NSE",
            segment="NSE_EQ",
            calendar_version="synth_schedule_overlap",
            snapshot_id="synth_schedule_overlap",
            coverage_start=date(2026, 7, 1),
            coverage_end=date(2026, 7, 3),
            timezone="Asia/Kolkata",
            sources=(_synth_source(covered_from=date(2026, 7, 1), covered_to=date(2026, 7, 3)),),
            schedule_windows=(
                ScheduleWindowRef(
                    schedule_id="schedule_a",
                    version="2.0",
                    effective_from=date(2026, 7, 1),
                    effective_to=date(2026, 7, 2),
                    source_refs=("synth_src",),
                ),
                ScheduleWindowRef(
                    schedule_id="schedule_b",
                    version="2.0",
                    effective_from=date(2026, 7, 2),
                    effective_to=date(2026, 7, 3),
                    source_refs=("synth_src",),
                ),
            ),
            calendar_complete=True,
        )


@pytest.mark.unit
def test_regular_day_resolution_uses_effective_schedule_window_metadata() -> None:
    snapshot = TradingCalendarSnapshot(
        exchange="NSE",
        segment="NSE_EQ",
        calendar_version="synth_schedule_window",
        snapshot_id="synth_schedule_window",
        coverage_start=date(2026, 7, 1),
        coverage_end=date(2026, 7, 3),
        timezone="Asia/Kolkata",
        sources=(_synth_source(covered_from=date(2026, 7, 1), covered_to=date(2026, 7, 3)),),
        schedule_windows=(
            ScheduleWindowRef(
                schedule_id="custom_nse_cash_session",
                version="9.9",
                effective_from=date(2026, 7, 1),
                effective_to=date(2026, 7, 3),
                source_refs=("synth_src",),
                continuous_start=time(10, 0),
                continuous_end=time(10, 55),
            ),
        ),
        calendar_complete=True,
        review_status="verified_complete",
    )
    resolved = snapshot.resolve_day(date(2026, 7, 1))
    assert resolved.schedule is not None
    assert resolved.schedule.schedule_id == "custom_nse_cash_session"
    assert resolved.schedule.version == "9.9"
    assert len(resolved.continuous_slots_ist) == 12
    assert resolved.continuous_slots_ist[0].time() == time(10, 0)
    assert resolved.continuous_slots_ist[-1].time() == time(10, 55)


@pytest.mark.unit
def test_phase35_2022_to_2026_v2_snapshots_load_and_stay_fail_closed() -> None:
    for name in (
        "nse_eq_calendar_2022_v1_partial.json",
        "nse_eq_calendar_2023_v1_partial.json",
        "nse_eq_calendar_2024_v1_partial.json",
        "nse_eq_calendar_2025_v1_partial.json",
        "nse_eq_calendar_2026_v2.json",
    ):
        snap = load_calendar_snapshot(REPO_ROOT / "configs" / "calendars" / name)
        assert snap.calendar_complete is False

    cal_2022 = load_calendar_snapshot(
        REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2022_v1_partial.json"
    )
    m22 = cal_2022.resolve_day(date(2022, 10, 24))
    assert m22.day_type == CalendarDayType.MUHURAT_SESSION.value
    assert len(m22.continuous_slots_ist) == 12
    assert m22.continuous_slots_ist[0].time() == time(18, 15)
    assert m22.continuous_slots_ist[-1].time() == time(19, 10)

    cal_2024 = load_calendar_snapshot(
        REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2024_v1_partial.json"
    )
    assert cal_2024.resolve_day(date(2024, 5, 20)).is_trading_day is False
    assert len(cal_2024.resolve_day(date(2024, 11, 1)).continuous_slots_ist) == 12

    cal_2025 = load_calendar_snapshot(
        REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2025_v1_partial.json"
    )
    assert cal_2025.resolve_day(date(2025, 2, 1)).is_trading_day is True
    assert len(cal_2025.resolve_day(date(2025, 2, 1)).continuous_slots_ist) == 75
    assert cal_2025.resolve_day(date(2025, 10, 21)).continuous_slots_ist[0].time() == time(13, 45)

    cal_2026_v2 = load_calendar_snapshot(
        REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2026_v2.json"
    )
    assert cal_2026_v2.supersedes_version == "nse_cm_2026_v1"
    dec07 = cal_2026_v2.resolve_day(
        date(2026, 12, 7),
        cas_eligible=True,
        cas_eligible_as_of_date=date(2026, 12, 7),
    )
    assert dec07.is_verified is True
    assert len(dec07.continuous_slots_ist) == 75
    assert len(dec07.closing_auction_slots_ist) == 2
