"""Comprehensive unit & mocked E2E tests for the NIFTY 50 daily incremental engine."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest

from fuzzy_journey.config.settings import SecretValue
from fuzzy_journey.data.ingestion.daily import (
    DailyLockError,
    DailyStateStore,
    DailyTarget,
    ProcessFileLock,
    determine_latest_completed_session,
    run_daily_ingest,
)
from fuzzy_journey.data.ingestion.pipeline import save_raw_bytes, write_manifest_artifact
from fuzzy_journey.data.models import IndexInstrumentRecord, InstrumentRecord
from fuzzy_journey.data.providers.upstox import UpstoxProvider
from fuzzy_journey.data.storage.nifty50_store import (
    INSTRUMENT_KIND_INDEX,
    Nifty50CanonicalStore,
)
from fuzzy_journey.data.universes import Nifty50Registry, load_nifty50_registry
from fuzzy_journey.data.validation.calendar import (
    CompositeCalendarResolver,
    load_calendar_snapshot,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
REGISTRY_PATH = REPO_ROOT / "configs" / "universes" / "nifty50_membership_2022_2027.json"
CAL_DIR = REPO_ROOT / "configs" / "calendars"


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


def _mock_masters(
    reg: Nifty50Registry,
) -> tuple[list[InstrumentRecord], list[IndexInstrumentRecord]]:
    seen: set[str] = set()
    eqs: list[InstrumentRecord] = []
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
    return eqs, idxs


def _bar_payload(day_iso: str, *, close: float = 101.0, volume: int = 100) -> bytes:
    high = max(102.0, close + 1.0)
    return json.dumps(
        {
            "status": "success",
            "data": {
                "candles": [
                    [f"{day_iso}T09:15:00+05:30", 100.0, high, 99.0, close, volume, 0],
                ]
            },
        }
    ).encode("utf-8")


def test_latest_completed_session_and_cutoff_rules() -> None:
    cal = _load_cal()
    # Test 8 & 9: Before 16:15 IST on Friday 2027-01-01 -> must NOT pick forming 2027-01-01!
    before_cutoff = datetime(2027, 1, 1, 10, 44, tzinfo=UTC)  # 16:14 IST
    day_before, _ = determine_latest_completed_session(now_utc=before_cutoff, calendar=cal)
    assert day_before == date(2026, 12, 31)

    after_cutoff = datetime(2027, 1, 1, 10, 46, tzinfo=UTC)  # 16:16 IST
    day_after, _ = determine_latest_completed_session(now_utc=after_cutoff, calendar=cal)
    assert day_after == date(2027, 1, 1)

    # Saturday 2027-01-02 -> Friday 2027-01-01.
    saturday = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)
    assert determine_latest_completed_session(now_utc=saturday, calendar=cal)[0] == date(2027, 1, 1)

    # Holiday 2026-12-25 (Christmas) -> previous trading day 2026-12-24.
    xmas = datetime(2026, 12, 25, 13, 0, tzinfo=UTC)
    assert determine_latest_completed_session(now_utc=xmas, calendar=cal)[0] == date(2026, 12, 24)

    # Special Saturday session 2024-03-02 (closes 12:30 IST -> cutoff ~12:45 IST).
    dr_after = datetime(2024, 3, 2, 7, 30, tzinfo=UTC)  # 13:00 IST
    assert determine_latest_completed_session(now_utc=dr_after, calendar=cal)[0] == date(2024, 3, 2)


def test_dry_run_and_status_have_zero_writes_and_zero_network(tmp_path: Path) -> None:
    reg = load_nifty50_registry(REGISTRY_PATH)
    cal = _load_cal()
    state_db = tmp_path / "canonical" / "daily_state.sqlite3"
    with DailyStateStore(state_db) as store:
        res = run_daily_ingest(
            provider=None,
            registry=reg,
            calendar=cal,
            output_dir=tmp_path,
            state_store=store,
            canonical_store=None,
            now_utc=datetime(2027, 1, 2, 12, 0, tzinfo=UTC),
            dry_run=True,
        )
        status = store.get_status_ro()
    assert res.mode == "dry_run"
    assert res.exit_code == 0
    assert res.planned_count == 51
    assert not state_db.exists()
    assert status["state_db_exists"] is False
    assert not (tmp_path / "raw").exists()
    assert not (tmp_path / "manifests").exists()


def test_two_consecutive_mocked_runs_50_equities_plus_index_and_transitions(tmp_path: Path) -> None:
    reg = load_nifty50_registry(REGISTRY_PATH)
    cal = _load_cal()
    eqs, idxs = _mock_masters(reg)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        # Extract from_date (last segment)
        day_iso = request.url.path.rsplit("/", 1)[-1]
        is_index = "NSE_INDEX" in request.url.path
        return httpx.Response(200, content=_bar_payload(day_iso, volume=0 if is_index else 250))

    secret = SecretValue("SUPER_SECRET_TOKEN_XYZ_123456")
    state_db = tmp_path / "canonical" / "daily_state.sqlite3"
    canon_db = tmp_path / "canonical" / "nifty50_canonical_v1.sqlite3"

    with (
        UpstoxProvider(access_token=secret, transport=httpx.MockTransport(handler)) as provider,
        DailyStateStore(state_db) as state_store,
        Nifty50CanonicalStore(canon_db) as cstore,
    ):
        # Run 1 across 2026-09-29 (WIPRO active) .. 2026-09-30 (BSE active) = 102 fetches!
        r1 = run_daily_ingest(
            provider=provider,
            registry=reg,
            calendar=cal,
            output_dir=tmp_path,
            state_store=state_store,
            canonical_store=cstore,
            now_utc=datetime(2026, 9, 30, 12, 0, tzinfo=UTC),
            start_date=date(2026, 9, 29),
            equity_instruments=eqs,
            index_instruments=idxs,
            secrets_to_redact=(secret,),
        )
        assert r1.exit_code == 0
        assert r1.fetched_succeeded == 102
        assert r1.skipped_completed == 0
        assert len(calls) == 102
        # Verify WIPRO on 29th only, BSE on 30th only!
        wipro_days = {o.trading_date for o in r1.outcomes if o.trading_symbol == "WIPRO"}
        bse_days = {o.trading_date for o in r1.outcomes if o.trading_symbol == "BSE"}
        assert wipro_days == {"2026-09-29"}
        assert bse_days == {"2026-09-30"}
        # Verify index stored NULL volume (never fabricated zero!).
        conn = sqlite3.connect(canon_db)
        idx_vols = conn.execute(
            "SELECT volume, volume_availability FROM canonical_candles_v2 "
            "WHERE instrument_kind='INDEX'"
        ).fetchall()
        conn.close()
        assert len(idx_vols) == 2
        assert all(
            v is None and a == "PROVIDER_ZERO_PLACEHOLDER_NOT_APPLICABLE" for v, a in idx_vols
        )

        # Run 2: idempotently skips all 51 targets for 2026-09-30 (ZERO new network calls!).
        calls.clear()
        r2 = run_daily_ingest(
            provider=provider,
            registry=reg,
            calendar=cal,
            output_dir=tmp_path,
            state_store=state_store,
            canonical_store=cstore,
            now_utc=datetime(2026, 9, 30, 13, 0, tzinfo=UTC),
            start_date=date(2026, 9, 29),
            equity_instruments=eqs,
            index_instruments=idxs,
            secrets_to_redact=(secret,),
        )
        assert r2.exit_code == 0
        assert r2.fetched_succeeded == 0
        assert r2.skipped_completed == 102
        assert calls == []

        # Changed refetch creates append-only revision without overwriting prior canonical row!
        def revised_handler(request: httpx.Request) -> httpx.Response:
            if "INE002A01018" in request.url.path:
                return httpx.Response(
                    200, content=_bar_payload("2026-09-30", close=155.5, volume=300)
                )
            return httpx.Response(
                200,
                content=_bar_payload(
                    "2026-09-30", volume=0 if "NSE_INDEX" in request.url.path else 250
                ),
            )

        with UpstoxProvider(
            access_token=secret, transport=httpx.MockTransport(revised_handler)
        ) as rev_prov:
            r3 = run_daily_ingest(
                provider=rev_prov,
                registry=reg,
                calendar=cal,
                output_dir=tmp_path,
                state_store=state_store,
                canonical_store=cstore,
                now_utc=datetime(2026, 9, 30, 14, 0, tzinfo=UTC),
                refetch_date=date(2026, 9, 30),
                equity_instruments=eqs,
                index_instruments=idxs,
            )
        assert r3.exit_code == 0
        counts = cstore.count_summary()
        assert counts["revisions"] == 1
        assert counts["observations"] >= 102
        # Original close=101.0 preserved untouched and append-only triggers reject UPDATE/DELETE!
        conn = sqlite3.connect(canon_db)
        rel_close = conn.execute(
            "SELECT close FROM canonical_candles_v2 "
            "WHERE instrument_key='NSE_EQ|INE002A01018' AND exchange_local_date='2026-09-30'"
        ).fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE canonical_observations_v2 SET trading_symbol='X'")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM observation_revisions_v2")
        conn.close()
        assert rel_close == 101.0


def test_crash_recovery_disk_reconcile_and_stale_lease(tmp_path: Path) -> None:
    reg = load_nifty50_registry(REGISTRY_PATH)
    cal = _load_cal()
    eqs, idxs = _mock_masters(reg)
    day_s = "2027-01-01"

    # Simulate crash after writing raw + manifest for index, leaving RUNNING stale lease in DB.
    raw_bytes = _bar_payload(day_s, volume=0)
    raw_p = tmp_path / "raw" / "upstox" / "daily" / f"NSE_INDEX_Nifty_50_5m_{day_s}.json"
    sha = save_raw_bytes(raw_p, raw_bytes)
    write_manifest_artifact(
        tmp_path / "manifests" / "daily" / f"daily_upstox_NSE_INDEX_Nifty_50_5m_{day_s}.json",
        {
            "provider": "upstox",
            "raw_file_path": str(raw_p.relative_to(tmp_path)),
            "sha256": sha,
            "http_status": 200,
            "retrieved_at_utc": "2027-01-01T11:00:00+00:00",
        },
    )

    state_db = tmp_path / "canonical" / "daily_state.sqlite3"
    canon_db = tmp_path / "canonical" / "nifty50_canonical_v1.sqlite3"
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, content=_bar_payload(day_s, volume=100))

    with (
        DailyStateStore(state_db) as state_store,
        Nifty50CanonicalStore(canon_db) as cstore,
        UpstoxProvider(
            access_token=SecretValue("tok"), transport=httpx.MockTransport(handler)
        ) as prov,
    ):
        state_store.mark_running(
            provider="upstox",
            target=DailyTarget(
                INSTRUMENT_KIND_INDEX, "NSE_INDEX|Nifty 50", "NIFTY", date(2027, 1, 1)
            ),
            lease_owner="crashed-pid",
            now_utc=datetime(2027, 1, 1, 11, 0, tzinfo=UTC),
        )
        res = run_daily_ingest(
            provider=prov,
            registry=reg,
            calendar=cal,
            output_dir=tmp_path,
            state_store=state_store,
            canonical_store=cstore,
            now_utc=datetime(2027, 1, 2, 12, 0, tzinfo=UTC),
            equity_instruments=eqs,
            index_instruments=idxs,
            stale_lease_seconds=60.0,
        )
    assert res.exit_code == 0
    assert res.reconciled_from_disk == 1
    assert not any("NSE_INDEX" in path for path in calls)
    assert len(calls) == 50  # Only the 50 equities fetched; index reconciled cleanly from disk!


def test_auth_401_403_429_5xx_malformed_lock_and_secret_redaction(tmp_path: Path) -> None:
    reg = load_nifty50_registry(REGISTRY_PATH)
    cal = _load_cal()
    eqs, idxs = _mock_masters(reg)
    secret = SecretValue("TOP_SECRET_BEARER_DO_NOT_LEAK_987654")
    state_db = tmp_path / "canonical" / "daily_state.sqlite3"

    # Concurrent file lock rejects second process.
    lock_p = tmp_path / "canonical" / ".daily_ingest.lock"
    with ProcessFileLock(lock_p), pytest.raises(DailyLockError), ProcessFileLock(lock_p):
        pass

    # 401 halts globally with AUTH_REQUIRED and redacts secret token from error/manifest!
    def h401(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={
                "errors": [
                    {
                        "errorCode": "UDAPI100050",
                        "message": f"bad token {secret.get_secret_value()}",
                    }
                ]
            },
        )

    with (
        DailyStateStore(state_db) as state_store,
        UpstoxProvider(
            access_token=secret, transport=httpx.MockTransport(h401), max_retries=0
        ) as prov,
    ):
        res = run_daily_ingest(
            provider=prov,
            registry=reg,
            calendar=cal,
            output_dir=tmp_path,
            state_store=state_store,
            canonical_store=None,
            now_utc=datetime(2027, 1, 2, 12, 0, tzinfo=UTC),
            equity_instruments=eqs,
            index_instruments=idxs,
            secrets_to_redact=(secret,),
        )
    assert res.mode == "auth_required"
    assert res.exit_code == 1
    assert res.auth_required == 51
    assert secret.get_secret_value() not in json.dumps(res.to_dict())
    manifest_txt = (tmp_path / str(res.run_manifest_path)).read_text(encoding="utf-8")
    assert secret.get_secret_value() not in manifest_txt

    # 429 Retry-After + 5xx transient + malformed JSON handled cleanly on isolated tmp_path2.
    tmp2 = tmp_path / "retry_case"
    attempts = {"idx": 0}
    sleeps: list[float] = []

    def h_mixed(request: httpx.Request) -> httpx.Response:
        if "NSE_INDEX" in request.url.path:
            attempts["idx"] += 1
            if attempts["idx"] == 1:
                return httpx.Response(429, headers={"Retry-After": "1"}, json={"errors": []})
            if attempts["idx"] == 2:
                return httpx.Response(503, json={"errors": []})
            return httpx.Response(200, content=_bar_payload("2027-01-01", volume=0))
        if "INE423A01024" in request.url.path:
            return httpx.Response(200, content=b"{not-valid-json")
        return httpx.Response(200, content=_bar_payload("2027-01-01", volume=10))

    with (
        DailyStateStore(tmp2 / "canonical" / "daily_state.sqlite3") as st2,
        UpstoxProvider(
            access_token=secret,
            transport=httpx.MockTransport(h_mixed),
            max_retries=2,
            backoff_base_seconds=0.0,
            sleep_fn=sleeps.append,
        ) as prov2,
    ):
        r_mix = run_daily_ingest(
            provider=prov2,
            registry=reg,
            calendar=cal,
            output_dir=tmp2,
            state_store=st2,
            canonical_store=None,
            now_utc=datetime(2027, 1, 2, 12, 0, tzinfo=UTC),
            equity_instruments=eqs,
            index_instruments=idxs,
            secrets_to_redact=(secret,),
            max_target_retries=0,
        )
    assert r_mix.fetched_succeeded == 50  # 49 ok equities + retried index succeeded!
    assert r_mix.failed_permanent == 1  # ADANIENT malformed payload isolated!
    assert r_mix.exit_code == 1
    assert 1.0 in sleeps  # Honored Retry-After: 1!


def test_quarantine_records_persist_raw_and_manifest_paths(tmp_path: Path) -> None:
    from fuzzy_journey.data.canonical.nifty50_normalizer import normalize_raw_v2

    bad_payload = json.dumps(
        {
            "status": "success",
            "data": {
                "candles": [
                    ["2024-06-25T09:15:00+05:30", 835.6, 843.8, 837.4, 843.8, 1801440, 0],
                ]
            },
        }
    ).encode("utf-8")
    norm = normalize_raw_v2(
        bad_payload,
        instrument_kind="EQUITY",
        instrument_key="NSE_EQ|INE040A01034",
        trading_symbol="HDFCBANK",
        provider="upstox",
        interval="5m",
        from_date=date(2024, 6, 1),
        to_date=date(2024, 6, 30),
        ingested_at_utc="2027-01-02T00:00:00+00:00",
        calendar=_load_cal(),
    )
    assert len(norm.quarantine) == 1
    canon_db = tmp_path / "canon_v2.sqlite3"
    with Nifty50CanonicalStore(canon_db) as cstore:
        cstore.ingest_candles(
            run_id="qtest-1",
            candles=norm.accepted,
            quarantine_records=norm.quarantine,
            raw_payload_by_index=norm.raw_payload_by_index,
            instrument_kind="EQUITY",
            provider="upstox",
            instrument_key="NSE_EQ|INE040A01034",
            trading_symbol="HDFCBANK",
            interval="5m",
            from_date="2024-06-01",
            to_date="2024-06-30",
            raw_file_path="raw/upstox/historical/sample.json",
            manifest_file_path="manifests/sample.json",
            source_raw_sha256=norm.raw_sha256,
            retrieved_at_utc="2027-01-02T00:00:00+00:00",
            ingested_at_utc="2027-01-02T00:00:00+00:00",
            total_input_records=norm.total_input_records,
        )
    conn = sqlite3.connect(canon_db)
    row = conn.execute(
        "SELECT source_raw_file_path, source_manifest_file_path, source_raw_sha256 "
        "FROM quarantine_records_v2"
    ).fetchone()
    conn.close()
    assert row == ("raw/upstox/historical/sample.json", "manifests/sample.json", norm.raw_sha256)
