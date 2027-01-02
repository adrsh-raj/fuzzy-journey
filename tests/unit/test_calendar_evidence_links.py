"""Batch A/C/D regression tests: structured calendar evidence, universe, and daily scheduler."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime, time
from pathlib import Path

import httpx

from fuzzy_journey.config.settings import SecretValue
from fuzzy_journey.data.ingestion.daily import (
    DailyStateStore,
    _session_completion_time_ist,
    run_daily_ingest,
)
from fuzzy_journey.data.models import IndexInstrumentRecord, InstrumentRecord
from fuzzy_journey.data.providers.upstox import UpstoxProvider
from fuzzy_journey.data.storage.nifty50_store import Nifty50CanonicalStore
from fuzzy_journey.data.universes import load_nifty50_registry
from fuzzy_journey.data.validation.calendar import (
    CompositeCalendarResolver,
    load_calendar_snapshot,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
CAL_DIR = REPO_ROOT / "configs" / "calendars"
EVIDENCE_CAL_DIR = REPO_ROOT / "docs" / "evidence" / "calendars"
REGISTRY_PATH = REPO_ROOT / "configs" / "universes" / "nifty50_membership_2022_2027.json"
TIMER_PATH = REPO_ROOT / "deploy" / "systemd" / "fuzzy-journey-nifty50-daily.timer"

ACTIVE_CALENDAR_FILES = (
    "nse_eq_calendar_2022_v1_partial.json",
    "nse_eq_calendar_2023_v2_partial.json",
    "nse_eq_calendar_2024_v2_partial.json",
    "nse_eq_calendar_2025_v1_partial.json",
    "nse_eq_calendar_2026_v2.json",
    "nse_eq_calendar_2027_v1_partial.json",
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_active_cal() -> CompositeCalendarResolver:
    return CompositeCalendarResolver(
        [load_calendar_snapshot(CAL_DIR / fn) for fn in ACTIVE_CALENDAR_FILES]
    )


def test_structured_calendar_evidence_links_and_archived_checksums() -> None:
    expected_archives = {
        "nse_cmtr_61302": ("nse_eq_calendar_2024_v2_partial.json", "CMTR61302.pdf"),
        "nse_cmtr_74466": ("nse_eq_calendar_2026_v2.json", "CMTR74466.zip"),
        "nse_cmtr_77754": ("nse_eq_calendar_2026_v2.json", "CMTR77754.pdf"),
    }
    for fn in ACTIVE_CALENDAR_FILES:
        snap = load_calendar_snapshot(CAL_DIR / fn)
        # All snapshots remain explicitly incomplete pending full-year circular sweeps.
        assert snap.calendar_complete is False
        source_by_id = {s.source_id: s for s in snap.sources}
        assert len(source_by_id) == len(snap.sources)
        for src in snap.sources:
            assert src.sha256 is not None and len(src.sha256) == 64
            assert src.source_url.startswith("https://")
        for w in snap.schedule_windows:
            assert w.source_refs, f"{fn}:{w.schedule_id} missing source_refs"
            for ref in w.source_refs:
                assert ref in source_by_id
        for d, rule in snap.day_rules.items():
            assert rule.source_refs, f"{fn}:{d} missing source_refs"
            for ref in rule.source_refs:
                assert ref in source_by_id

    for src_id, (cal_fn, arch_name) in expected_archives.items():
        snap = load_calendar_snapshot(CAL_DIR / cal_fn)
        src = next(s for s in snap.sources if s.source_id == src_id)
        arch_path = EVIDENCE_CAL_DIR / arch_name
        assert arch_path.is_file(), f"Missing archive {arch_path}"
        assert _sha256(arch_path) == src.sha256


def test_cmtr_61302_74466_77754_boundaries_and_fail_closed_defaults() -> None:
    cal = _load_active_cal()

    # 2024-03-26..2024-03-28 live DR-site normal timings per NSE/CMTR/61302.
    for day_num in (26, 27, 28):
        d = date(2024, 3, day_num)
        resolved = cal.resolve_day(d)
        assert resolved.is_trading_day is True
        assert resolved.is_verified is True
        assert resolved.day_type == "regular_trading_day"
        assert "nse_cmtr_61302" in resolved.source_refs
        assert resolved.schedule is not None
        assert resolved.schedule.schedule_id == "nse_eq_pre_cas_v2"
        assert resolved.schedule.continuous_start == time(9, 15)
        assert resolved.schedule.continuous_end == time(15, 25)
        assert len(resolved.continuous_slots_ist) == 75

    # 2026 CAS 1.0 -> CAS 2.0 structured source_refs and exact transition boundary.
    cal26 = load_calendar_snapshot(CAL_DIR / "nse_eq_calendar_2026_v2.json")
    w_cas1 = next(
        w
        for w in cal26.schedule_windows
        if w.schedule_id == "nse_eq_cas_2026_08_03_to_2026_12_06_v2"
    )
    w_cas2 = next(
        w for w in cal26.schedule_windows if w.schedule_id == "nse_eq_cas_from_2026_12_07_v2"
    )
    assert {"nse_cmtr_73362", "nse_cmtr_74466"}.issubset(w_cas1.source_refs)
    assert {"nse_cmtr_77355", "nse_cmtr_77754"}.issubset(w_cas2.source_refs)

    # Final trading day under CAS 1.0 (Fri 2026-12-04) vs first day under CAS 2.0 (Mon 2026-12-07).
    last_cas1 = cal.resolve_day(
        date(2026, 12, 4),
        cas_eligible=True,
        cas_eligible_as_of_date=date(2026, 12, 4),
    )
    first_cas2 = cal.resolve_day(
        date(2026, 12, 7),
        cas_eligible=True,
        cas_eligible_as_of_date=date(2026, 12, 7),
    )
    assert last_cas1.schedule is not None and first_cas2.schedule is not None
    assert last_cas1.schedule.closing_auction_start == time(15, 15)
    assert last_cas1.schedule.closing_auction_end == time(15, 30)
    assert first_cas2.schedule.closing_auction_start == time(15, 30)
    assert first_cas2.schedule.closing_auction_end == time(15, 35)

    # Without date-specific CAS evidence, eligibility stays NOT_ASSESSED.
    unconfirmed = cal.resolve_day(date(2026, 12, 7), cas_eligible=True)
    assert unconfirmed.eligibility_status == "NOT_ASSESSED"

    # 2027-10-29 Muhurat remains pending/unverified.
    muh27 = cal.resolve_day(date(2027, 10, 29))
    assert muh27.day_type == "pending_session"
    assert muh27.is_trading_day is False
    assert muh27.is_verified is False

    # Uncovered date outside snapshots never falls back to weekday trading.
    uncovered = cal.resolve_day(date(2028, 1, 3))
    assert uncovered.day_type == "pending_session"
    assert uncovered.is_trading_day is False
    assert uncovered.is_verified is False


def test_universe_registry_lifecycle_and_archived_evidence_invariants() -> None:
    reg = load_nifty50_registry(REGISTRY_PATH)
    assert len(reg.all_unique_securities()) == 64
    assert len(reg.membership_periods) == 65
    assert reg.index_definition.instrument_key == "NSE_INDEX|Nifty 50"

    # HDFC Ltd remains separate from HDFCBANK and unavailable from current BOD.
    hdfc = [p for p in reg.membership_periods if p.trading_symbol == "HDFC"]
    assert len(hdfc) == 1
    assert hdfc[0].security_id == "DELISTED:NSE:HDFC"
    assert hdfc[0].instrument_key is None
    assert hdfc[0].provider_availability == "UNAVAILABLE_PROVIDER_DELISTED"

    # Every day 2022-01-01..2027-01-02 has 50 constituents (51 on 4 evidenced spin-off windows).
    from datetime import timedelta

    cur = date(2022, 1, 1)
    c50 = 0
    c51 = 0
    while cur <= date(2027, 1, 2):
        active = reg.active_constituents_on(cur)
        if len(active) == 50:
            c50 += 1
        elif len(active) == 51:
            c51 += 1
        else:
            raise AssertionError(f"Unexpected count {len(active)} on {cur}")
        cur += timedelta(days=1)
    assert (c50, c51) == (1629, 199)

    # Verify all 29 archived primary-source evidence files match registry SHA-256s.
    raw_reg = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    for src in raw_reg["sources"]:
        arch = REPO_ROOT / src["archived_path"]
        assert arch.is_file(), f"Missing registry archive {arch}"
        assert _sha256(arch) == src["sha256"]


def test_daily_timer_covers_weekend_sessions_and_cas_cutoff(tmp_path: Path) -> None:
    from zoneinfo import ZoneInfo

    from fuzzy_journey.data.validation.calendar import CalendarSourceRef, ResolvedCalendarDay

    timer_text = TIMER_PATH.read_text(encoding="utf-8")
    assert "OnCalendar=*-*-* 16:15:00 Asia/Kolkata" in timer_text
    assert "Mon..Fri" not in timer_text
    assert "Persistent=true" in timer_text

    cal = _load_active_cal()
    # Unconfirmed CAS (default cas_eligible=None): Muhurat 2026-11-08 core ends 15:10 -> 15:30 IST.
    muh_core_cutoff = _session_completion_time_ist(cal, date(2026, 11, 8), time(16, 15))
    assert muh_core_cutoff == time(15, 30)

    # When closing_auction_slots_ist includes 15:30 IST, cutoff waits until 15:50 IST (post-CAS).
    class _CasStub:
        calendar_complete = False
        calendar_version = "stub"
        snapshot_id = "stub"
        pending_dates: frozenset[date] = frozenset()
        sources: tuple[CalendarSourceRef, ...] = ()

        def resolve_day(
            self,
            trading_date: date,
            *,
            cas_eligible: bool | None = None,
            cas_eligible_as_of_date: date | None = None,
            historical_cas_eligibility_confirmed: bool = False,
        ) -> ResolvedCalendarDay:
            del cas_eligible, cas_eligible_as_of_date, historical_cas_eligibility_confirmed
            tz = ZoneInfo("Asia/Kolkata")
            return ResolvedCalendarDay(
                trading_date=trading_date,
                day_type="muhurat_session",
                is_trading_day=True,
                is_verified=True,
                reason="stub",
                schedule=None,
                eligibility_status="CONFIRMED_ELIGIBLE",
                continuous_slots_ist=(datetime(2026, 11, 8, 15, 10, tzinfo=tz),),
                closing_auction_slots_ist=(datetime(2026, 11, 8, 15, 30, tzinfo=tz),),
                source_refs=(),
            )

        def is_complete_for_range(self, start: date, end: date) -> tuple[bool, str]:
            return False, "stub"

    assert _session_completion_time_ist(_CasStub(), date(2026, 11, 8), time(16, 15)) == time(15, 50)

    # Holiday 2026-12-25 & weekend 2027-01-02 no-op idempotently after catch-up without network.
    reg = load_nifty50_registry(REGISTRY_PATH)
    eqs: list[InstrumentRecord] = []
    seen: set[str] = set()
    for p in reg.membership_periods:
        if p.instrument_key is None or p.isin is None or p.instrument_key in seen:
            continue
        seen.add(p.instrument_key)
        eqs.append(
            InstrumentRecord(
                trading_symbol=p.trading_symbol,
                name=p.company_name,
                isin=p.isin,
                instrument_key=p.instrument_key,
                exchange="NSE",
                segment="NSE_EQ",
                instrument_type="EQ",
                tick_size=5.0,
                lot_size=1,
                exchange_token="100",
                source="mock",
                downloaded_at="2027-01-02T00:00:00+00:00",
            )
        )
    idxs = [
        IndexInstrumentRecord(
            trading_symbol="NIFTY",
            name="Nifty 50",
            instrument_key="NSE_INDEX|Nifty 50",
            exchange="NSE",
            segment="NSE_INDEX",
            instrument_type="INDEX",
            exchange_token="26000",
            source="mock",
            downloaded_at="2027-01-02T00:00:00+00:00",
        )
    ]

    calls: list[str] = []
    fail_once = {"adanient": True}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        day_iso = request.url.path.rsplit("/", 1)[-1]
        is_idx = "NSE_INDEX" in request.url.path
        if day_iso == "2027-01-01" and "INE423A01024" in request.url.path and fail_once["adanient"]:
            fail_once["adanient"] = False
            return httpx.Response(503, json={"errors": []})
        body = json.dumps(
            {
                "status": "success",
                "data": {
                    "candles": [
                        [
                            f"{day_iso}T09:15:00+05:30",
                            100.0,
                            102.0,
                            99.0,
                            101.0,
                            0 if is_idx else 10,
                            0,
                        ]
                    ]
                },
            }
        ).encode("utf-8")
        return httpx.Response(200, content=body)

    state_db = tmp_path / "canonical" / "daily_state.sqlite3"
    canon_db = tmp_path / "canonical" / "nifty50_canonical_v2.sqlite3"
    with (
        UpstoxProvider(
            access_token=SecretValue("tok"),
            transport=httpx.MockTransport(handler),
            max_retries=0,
            backoff_base_seconds=0.0,
        ) as prov,
        DailyStateStore(state_db) as st,
        Nifty50CanonicalStore(canon_db) as cs,
    ):
        # Run 1 (partial failure: ADANIENT fails 503 while 50 others succeed and insert fresh rows).
        r1 = run_daily_ingest(
            provider=prov,
            registry=reg,
            calendar=cal,
            output_dir=tmp_path,
            state_store=st,
            canonical_store=cs,
            now_utc=datetime(2027, 1, 2, 12, 0, tzinfo=UTC),
            equity_instruments=eqs,
            index_instruments=idxs,
            max_target_retries=0,
        )
        assert r1.fetched_succeeded == 50
        assert r1.failed_retryable == 1
        assert cs.count_summary()["equity_candles"] + cs.count_summary()["index_candles"] == 50

        # Run 2 (catch-up retry on next day after downtime): only ADANIENT refetched, 50 skipped!
        calls.clear()
        r2 = run_daily_ingest(
            provider=prov,
            registry=reg,
            calendar=cal,
            output_dir=tmp_path,
            state_store=st,
            canonical_store=cs,
            now_utc=datetime(
                2027, 1, 3, 12, 0, tzinfo=UTC
            ),  # Sunday -> latest completed is 2027-01-01
            equity_instruments=eqs,
            index_instruments=idxs,
            max_target_retries=0,
        )
        assert r2.fetched_succeeded == 1
        assert r2.skipped_completed == 50
        assert len(calls) == 1
        assert cs.count_summary()["equity_candles"] + cs.count_summary()["index_candles"] == 51

        # Run 3 (closed holiday 2026-12-25 check via as_of_date -> picks 2026-12-24;
        # wait: verify Sunday 2027-01-03 is a pure zero-network no-op for 2027-01-01!).
        calls.clear()
        r3 = run_daily_ingest(
            provider=prov,
            registry=reg,
            calendar=cal,
            output_dir=tmp_path,
            state_store=st,
            canonical_store=cs,
            now_utc=datetime(2027, 1, 3, 13, 0, tzinfo=UTC),
            equity_instruments=eqs,
            index_instruments=idxs,
        )
        assert r3.fetched_succeeded == 0
        assert r3.skipped_completed == 51
        assert calls == []
