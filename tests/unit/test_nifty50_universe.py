"""Unit & adversarial tests for the point-in-time NIFTY 50 membership registry & calendars."""

from __future__ import annotations

import json
from datetime import date, time
from pathlib import Path

import pytest

from fuzzy_journey.data.universes import (
    UniverseRegistryError,
    load_nifty50_registry,
)
from fuzzy_journey.data.validation.calendar import (
    CalendarDayRule,
    CalendarError,
    CompositeCalendarResolver,
    load_calendar_snapshot,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
REGISTRY_PATH = REPO_ROOT / "configs" / "universes" / "nifty50_membership_2022_2027.json"
CAL_DIR = REPO_ROOT / "configs" / "calendars"


def _copy_registry_dict() -> dict[str, object]:
    data: dict[str, object] = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    return data


def test_real_registry_loads_and_covers_all_dates_without_backprojection() -> None:
    reg = load_nifty50_registry(REGISTRY_PATH)
    assert reg.index_definition.instrument_key == "NSE_INDEX|Nifty 50"
    assert len(reg.all_unique_securities()) == 64
    assert len(reg.membership_periods) == 65

    # Test 1: Today's constituents (BSE, ETERNAL, INDIGO, TRENT, BEL, SHRIRAMFIN, ADANIENT,
    # APOLLOHOSP, JIOFIN, MAXHEALTH) are NOT back-projected into 2022-01-03!
    jan_2022 = {p.trading_symbol for p in reg.active_constituents_on(date(2022, 1, 3))}
    assert len(jan_2022) == 50
    for late_entrant in (
        "APOLLOHOSP",
        "ADANIENT",
        "SHRIRAMFIN",
        "BEL",
        "TRENT",
        "ETERNAL",
        "JIOFIN",
        "INDIGO",
        "MAXHEALTH",
        "BSE",
    ):
        assert late_entrant not in jan_2022
    for exited_stock in (
        "IOC",
        "SHREECEM",
        "HDFC",
        "UPL",
        "DIVISLAB",
        "BPCL",
        "BRITANNIA",
        "HEROMOTOCO",
        "INDUSINDBK",
        "WIPRO",
    ):
        assert exited_stock in jan_2022


def test_changes_apply_on_effective_date_not_announcement_date() -> None:
    reg = load_nifty50_registry(REGISTRY_PATH)
    # Test 2: BSE announced 2026-08-10, effective 2026-09-30 (replaces WIPRO).
    assert not reg.is_in_index("NSE_EQ|INE118H01025", date(2026, 8, 10))
    assert not reg.is_in_index("NSE_EQ|INE118H01025", date(2026, 9, 29))
    assert reg.is_in_index("NSE_EQ|INE075A01022", date(2026, 9, 29))
    assert reg.is_in_index("NSE_EQ|INE118H01025", date(2026, 9, 30))
    assert not reg.is_in_index("NSE_EQ|INE075A01022", date(2026, 9, 30))

    # APOLLOHOSP announced 2022-02-24, effective 2022-03-31 (replaces IOC).
    assert not reg.is_in_index("NSE_EQ|INE437A01024", date(2022, 3, 30))
    assert reg.is_in_index("NSE_EQ|INE242A01010", date(2022, 3, 30))
    assert reg.is_in_index("NSE_EQ|INE437A01024", date(2022, 3, 31))
    assert not reg.is_in_index("NSE_EQ|INE242A01010", date(2022, 3, 31))


def test_hdfc_demergers_and_renames_preserve_distinct_identities() -> None:
    reg = load_nifty50_registry(REGISTRY_PATH)
    # Test 4: HDFC Ltd stays distinct from HDFC Bank Ltd and delisted honestly.
    hdfc_period = next(p for p in reg.membership_periods if p.trading_symbol == "HDFC")
    hdfcbank_period = next(p for p in reg.membership_periods if p.trading_symbol == "HDFCBANK")
    assert hdfc_period.security_id == "DELISTED:NSE:HDFC"
    assert hdfc_period.provider_availability == "UNAVAILABLE_PROVIDER_DELISTED"
    assert hdfc_period.instrument_key is None
    assert hdfc_period.effective_to == date(2023, 7, 13)
    assert hdfcbank_period.isin == "INE040A01034"
    assert reg.is_in_index("DELISTED:NSE:HDFC", date(2023, 7, 12))
    assert not reg.is_in_index("DELISTED:NSE:HDFC", date(2023, 7, 13))
    assert reg.is_in_index("NSE_EQ|INE214T01019", date(2023, 7, 13))  # LTM (formerly LTIM)
    assert not reg.is_in_index("NSE_EQ|INE214T01019", date(2024, 9, 30))

    # All 4 temporary demerger spin-offs yield exactly 51 active constituents.
    for spinoff_day, sym in (
        (date(2023, 7, 20), "JIOFIN"),
        (date(2023, 9, 6), "JIOFIN"),
        (date(2025, 1, 6), "ITCHOTELS"),
        (date(2025, 10, 14), "TMCV"),
        (date(2025, 12, 5), "KWIL"),
        (date(2026, 2, 23), "KWIL"),
    ):
        active = reg.active_constituents_on(spinoff_day)
        assert len(active) == 51
        assert sym in {p.trading_symbol for p in active}

    # Day after exclusion returns cleanly to 50.
    for post_day, sym in (
        (date(2023, 9, 7), "JIOFIN"),
        (date(2025, 2, 10), "ITCHOTELS"),
        (date(2025, 11, 17), "TMCV"),
        (date(2026, 2, 24), "KWIL"),
    ):
        active = reg.active_constituents_on(post_day)
        assert len(active) == 50
        assert sym not in {p.trading_symbol for p in active}

    # Renames keep stable ISINs and cite NSE CML circulars.
    eternal = next(p for p in reg.membership_periods if p.trading_symbol == "ETERNAL")
    assert eternal.isin == "INE758T01015"
    assert "ZOMATO" in eternal.historical_symbols
    tmpv = next(p for p in reg.membership_periods if p.trading_symbol == "TMPV")
    assert tmpv.isin == "INE155A01022"
    assert "TATAMOTORS" in tmpv.historical_symbols


def test_registry_rejects_49_51_and_overlapping_mappings(tmp_path: Path) -> None:
    # Test 3a: Drop one constituent -> 49 active fails closed.
    data49 = _copy_registry_dict()
    raw_periods = data49["membership_periods"]
    assert isinstance(raw_periods, list)
    periods = [p for p in raw_periods if p["trading_symbol"] != "TCS"]
    data49["membership_periods"] = periods
    p49 = tmp_path / "r49.json"
    p49.write_text(json.dumps(data49), encoding="utf-8")
    with pytest.raises(UniverseRegistryError, match="Constituent count invariant violated"):
        load_nifty50_registry(p49)

    # Test 3b: Add extra un-evidenced constituent -> 51 active fails closed.
    data51 = _copy_registry_dict()
    raw_periods51 = data51["membership_periods"]
    assert isinstance(raw_periods51, list)
    periods51 = list(raw_periods51)
    clone = dict(periods51[0])
    clone["security_id"] = "INE999Z01099"
    clone["isin"] = "INE999Z01099"
    clone["instrument_key"] = "NSE_EQ|INE999Z01099"
    clone["trading_symbol"] = "EXTRA"
    clone["effective_from"] = "2026-10-01"
    clone["effective_to"] = None
    clone["event_type"] = "inclusion"
    clone["announcement_date"] = "2026-09-01"
    periods51.append(clone)
    data51["membership_periods"] = periods51
    p51 = tmp_path / "r51.json"
    p51.write_text(json.dumps(data51), encoding="utf-8")
    with pytest.raises(UniverseRegistryError, match="Constituent count invariant violated"):
        load_nifty50_registry(p51)

    # Test 3c: Overlapping interval for same security_id fails closed.
    data_ov = _copy_registry_dict()
    raw_periods_ov = data_ov["membership_periods"]
    assert isinstance(raw_periods_ov, list)
    periods_ov = list(raw_periods_ov)
    jio_dup = next(p for p in periods_ov if p["trading_symbol"] == "JIOFIN")
    ov_clone = dict(jio_dup)
    ov_clone["effective_from"] = "2025-04-01"
    ov_clone["effective_to"] = None
    ov_clone["event_type"] = "inclusion"
    ov_clone["announcement_date"] = "2025-03-01"
    periods_ov.append(ov_clone)
    data_ov["membership_periods"] = periods_ov
    pov = tmp_path / "rov.json"
    pov.write_text(json.dumps(data_ov), encoding="utf-8")
    with pytest.raises(UniverseRegistryError, match="Overlapping membership intervals"):
        load_nifty50_registry(pov)


def test_2023_bakri_id_revision_2024_dr_split_and_2027_pending_isolation() -> None:
    snaps = [
        load_calendar_snapshot(CAL_DIR / fn)
        for fn in (
            "nse_eq_calendar_2022_v1_partial.json",
            "nse_eq_calendar_2023_v2_partial.json",
            "nse_eq_calendar_2024_v2_partial.json",
            "nse_eq_calendar_2025_v1_partial.json",
            "nse_eq_calendar_2026_v2.json",
            "nse_eq_calendar_2027_v1_partial.json",
        )
    ]
    comp = CompositeCalendarResolver(snaps)

    # NSE/CMTR/57285: 2023-06-28 trading day, 2023-06-29 Bakri Id holiday.
    d28 = comp.resolve_day(date(2023, 6, 28))
    d29 = comp.resolve_day(date(2023, 6, 29))
    assert d28.is_trading_day is True
    assert len(d28.continuous_slots_ist) == 75
    assert d29.is_trading_day is False
    assert d29.day_type == "exchange_holiday"

    # 2024 split Saturday DR sessions: 9 + 12 = 21 bars!
    mar02 = comp.resolve_day(date(2024, 3, 2))
    may18 = comp.resolve_day(date(2024, 5, 18))
    assert mar02.is_trading_day is True and len(mar02.continuous_slots_ist) == 21
    assert may18.is_trading_day is True and len(may18.continuous_slots_ist) == 21
    assert comp.resolve_day(date(2024, 1, 20)).is_trading_day is True
    assert comp.resolve_day(date(2024, 1, 22)).is_trading_day is False
    assert comp.resolve_day(date(2024, 11, 20)).is_trading_day is False

    # Future 2027-10-29 pending session does NOT appear in range ending 2027-01-01!
    _, reason = comp.is_complete_for_range(date(2022, 1, 1), date(2027, 1, 1))
    assert "2027-10-29" not in reason
    assert "PENDING_SESSION_DATES" not in reason

    # Overlapping extra_continuous_windows rejected.
    with pytest.raises(CalendarError, match="Overlapping continuous windows"):
        CalendarDayRule(
            trading_date=date(2024, 3, 2),
            day_type="special_session",
            reason="Bad overlap",
            continuous_start=time(9, 15),
            continuous_end=time(10, 0),
            extra_continuous_windows=((time(9, 55), time(10, 30)),),
        )
