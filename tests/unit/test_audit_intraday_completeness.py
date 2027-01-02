"""Unit tests for intraday 5-minute completeness audit and calendar coverage honesty."""

from __future__ import annotations

import csv
import importlib.util
import sqlite3
import sys
from datetime import date
from pathlib import Path
from types import ModuleType

from fuzzy_journey.data.storage.nifty50_store import Nifty50CanonicalStore
from fuzzy_journey.data.universes import load_nifty50_registry
from fuzzy_journey.data.validation.calendar import (
    CompositeCalendarResolver,
    load_calendar_snapshot,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "audit_nifty50_completeness.py"
REGISTRY_PATH = REPO_ROOT / "configs" / "universes" / "nifty50_membership_2022_2027.json"
CAL_DIR = REPO_ROOT / "configs" / "calendars"


def _load_audit_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("audit_nifty50_completeness", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["audit_nifty50_completeness"] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_cal() -> CompositeCalendarResolver:
    return CompositeCalendarResolver(
        [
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
    )


def test_calendar_coverage_and_special_dr_slots() -> None:
    mod = _load_audit_module()
    cal = _load_cal()

    # DR split session 2024-03-02: VERIFIED, 21 slots (09:15..09:55 + 11:30..12:25).
    dr_eq = mod.expected_slots_for_day(cal, date(2024, 3, 2), instrument_kind="EQUITY")
    dr_idx = mod.expected_slots_for_day(cal, date(2024, 3, 2), instrument_kind="INDEX")
    assert dr_eq.calendar_coverage == "VERIFIED"
    assert len(dr_eq.expected_slots) == 21
    assert dr_idx.expected_slots == dr_eq.expected_slots
    assert "09:55:00" in dr_eq.expected_slots
    assert "11:30:00" in dr_eq.expected_slots
    assert "10:00:00" not in dr_eq.expected_slots

    # Muhurat 2026-11-08: VERIFIED, 11 guaranteed core + 4 ambiguous CAS slots.
    muh_eq = mod.expected_slots_for_day(cal, date(2026, 11, 8), instrument_kind="EQUITY")
    assert muh_eq.calendar_coverage == "VERIFIED"
    assert len(muh_eq.expected_slots) == 11
    assert list(muh_eq.ambiguous_cas_slots) == ["15:15:00", "15:20:00", "15:25:00", "15:30:00"]

    # Partial regular weekday in 2024 vs verified schedule window in late 2026.
    assert (
        mod.expected_slots_for_day(
            cal, date(2024, 3, 4), instrument_kind="EQUITY"
        ).calendar_coverage
        == "PARTIAL"
    )
    cas2_eq = mod.expected_slots_for_day(cal, date(2026, 12, 8), instrument_kind="EQUITY")
    assert cas2_eq.calendar_coverage == "VERIFIED"
    assert len(cas2_eq.expected_slots) == 75
    assert list(cas2_eq.ambiguous_cas_slots) == ["15:30:00", "15:35:00"]

    # Uncovered date -> UNKNOWN with empty expected_slots (never weekday fallback).
    unk = mod.expected_slots_for_day(cal, date(2028, 1, 3), instrument_kind="EQUITY")
    assert unk.calendar_coverage == "UNKNOWN"
    assert unk.expected_slots == ()
    assert unk.ambiguous_cas_slots == ()


def test_evaluate_day_slots_missing_extra_off_grid_and_ambiguous() -> None:
    mod = _load_audit_module()
    cal = _load_cal()

    muh_exp = mod.expected_slots_for_day(cal, date(2026, 11, 8), instrument_kind="EQUITY")
    # 14 bars observed (11 core + 3 ambiguous), 0 missing, 0 extra.
    obs_muh = [
        "14:20:00",
        "14:25:00",
        "14:30:00",
        "14:35:00",
        "14:40:00",
        "14:45:00",
        "14:50:00",
        "14:55:00",
        "15:00:00",
        "15:05:00",
        "15:10:00",
        "15:15:00",
        "15:20:00",
        "15:25:00",
    ]
    out_muh = mod.evaluate_day_slots(muh_exp, obs_muh, quarantined_count=0)
    assert (out_muh.expected, out_muh.observed, out_muh.ambiguous_obs) == (11, 14, 3)
    assert (out_muh.missing, out_muh.extra, out_muh.off_grid, out_muh.quarantined) == (0, 0, 0, 0)

    # DR split missing 1 bar, plus 1 extra bar and 1 off-grid bar and 1 quarantined row.
    dr_exp = mod.expected_slots_for_day(cal, date(2024, 3, 2), instrument_kind="INDEX")
    obs_bad = [t for t in dr_exp.expected_slots if t != "11:30:00"] + ["13:00:00", "09:17:00"]
    out_bad = mod.evaluate_day_slots(dr_exp, obs_bad, quarantined_count=1)
    assert out_bad.missing == 1
    assert out_bad.missing_sample == ("11:30:00",)
    assert out_bad.extra == 1
    assert out_bad.extra_sample == ("13:00:00",)
    assert out_bad.off_grid == 1
    assert out_bad.off_grid_sample == ("09:17:00",)
    assert out_bad.quarantined == 1


def test_run_audit_end_to_end_flags_incomplete_present_date(tmp_path: Path) -> None:
    mod = _load_audit_module()
    reg = load_nifty50_registry(REGISTRY_PATH)
    canon_db = tmp_path / "canon_v2.sqlite3"
    state_db = tmp_path / "state.sqlite3"
    csv_out = tmp_path / "per_date.csv"

    with Nifty50CanonicalStore(canon_db) as store:
        store.load_membership_registry(reg, loaded_at_utc="2027-01-02T00:00:00+00:00")
    sconn = sqlite3.connect(state_db)
    sconn.execute("CREATE TABLE backfill_chunks (status TEXT NOT NULL)")
    sconn.execute("INSERT INTO backfill_chunks VALUES ('SUCCEEDED')")
    sconn.commit()
    sconn.close()

    cal = _load_cal()
    dr_slots = mod.expected_slots_for_day(
        cal, date(2024, 3, 2), instrument_kind="INDEX"
    ).expected_slots
    conn = sqlite3.connect(canon_db)
    # Insert 20 of 21 index bars on DR split date 2024-03-02 (missing 12:25:00).
    for idx, hhmmss in enumerate(dr_slots[:-1]):
        h, m = int(hhmmss[:2]), int(hhmmss[3:5])
        end_m = h * 60 + m + 5
        # Convert IST (UTC+05:30) cleanly for exact UTC check constraint.
        s_tot = h * 60 + m - 330
        e_tot = end_m - 330
        s_utc = f"2024-03-02T{s_tot // 60:02d}:{s_tot % 60:02d}:00+00:00"
        e_utc = f"2024-03-02T{e_tot // 60:02d}:{e_tot % 60:02d}:00+00:00"
        conn.execute(
            """
            INSERT INTO canonical_candles_v2 (
                instrument_kind, exchange, segment, instrument_key, trading_symbol, interval,
                bar_start_utc, bar_end_utc, exchange_local_date, exchange_local_time,
                original_source_timestamp, open, high, low, close, volume, open_interest,
                volume_availability, oi_availability, session_class,
                session_classification_version, session_schedule_id, provider,
                source_raw_sha256, source_record_index, ingested_at_utc,
                corporate_action_adjustment_status, normalization_version, schema_version,
                quality_flags_json
            ) VALUES (
                'INDEX', 'NSE', 'NSE_INDEX', 'NSE_INDEX|Nifty 50', 'NIFTY', '5m',
                ?, ?, '2024-03-02', ?, ?, 22000, 22010, 21990, 22005, NULL, NULL,
                'PROVIDER_ZERO_PLACEHOLDER_NOT_APPLICABLE',
                'PROVIDER_ZERO_PLACEHOLDER_NOT_APPLICABLE',
                'continuous', '1.0', 'nse_index_nifty50_special_override_v1', 'upstox',
                'deadbeef', ?, '2027-01-02T00:00:00+00:00', 'unconfirmed', '2.0', '2.0', '[]'
            )
            """,
            (s_utc, e_utc, hhmmss, f"2024-03-02T{hhmmss}+05:30", idx),
        )
    conn.execute(
        """
        INSERT INTO quarantine_records_v2 (
            instrument_kind, provider, source_raw_sha256, source_record_index,
            normalization_version, schema_version, instrument_key, trading_symbol, interval,
            original_source_timestamp, bar_start_utc, exchange_local_date, exchange_local_time,
            outcome, reason_codes_json, validation_messages_json, raw_payload_json,
            ingested_at_utc, source_raw_file_path, source_manifest_file_path
        ) VALUES (
            'INDEX', 'upstox', 'cafebabe', 99, '2.0', '2.0', 'NSE_INDEX|Nifty 50', 'NIFTY',
            '5m', '2024-03-02T12:25:00+05:30', '2024-03-02T06:55:00+00:00',
            '2024-03-02', '12:25:00', 'quarantined', '["LOW_ABOVE_OPEN_CLOSE"]', '["bad"]',
            '[]', '2027-01-02T00:00:00+00:00', 'raw/x.json', 'manifests/x.json'
        )
        """
    )
    conn.commit()
    conn.close()

    report = mod.run_audit(
        canonical_db=canon_db,
        backfill_state_db=state_db,
        from_date=date(2024, 3, 2),
        to_date=date(2024, 3, 2),
        per_date_csv=csv_out,
    )
    assert report["intraday_completeness_verdict"] == "PARTIAL"
    idx_s = report["index_series"]
    assert isinstance(idx_s, dict)
    assert idx_s["observed_trading_days"] == 1
    assert idx_s["intraday_complete_dates"] == 0
    assert idx_s["present_but_incomplete_dates"] == 1
    assert idx_s["expected_slots"] == 21
    assert idx_s["observed_slots"] == 20
    assert idx_s["missing_slots"] == 1
    assert idx_s["quarantined_slots"] == 1
    qprov = report["quarantine_provenance"]
    assert isinstance(qprov, list) and qprov[0]["source_raw_file_path"] == "raw/x.json"
    with csv_out.open(encoding="utf-8") as fh:
        rows = list(csv.reader(fh))
    assert rows[0][0] == "instrument_kind"
    assert len(rows) > 1
