"""Offline tests for backfill, completeness, and instrument tick-size guards."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from fuzzy_journey.config import SecretValue
from fuzzy_journey.data.canonical.models import CanonicalCandle, QuarantineRecord
from fuzzy_journey.data.ingestion import (
    BackfillStateStore,
    ChunkStatus,
    DeliveryClassification,
    RollingRateLimiter,
    plan_backfill_chunks,
    run_backfill,
)
from fuzzy_journey.data.instruments import require_verified_tick_size_unit
from fuzzy_journey.data.models import InstrumentLifecycle, InstrumentRecord
from fuzzy_journey.data.providers import UpstoxProvider
from fuzzy_journey.data.validation import (
    CalendarDayRule,
    CalendarDayType,
    CalendarSourceRef,
    MissingBarReason,
    ScheduleWindowRef,
    TradingCalendarSnapshot,
    evaluate_completeness,
    write_completeness_report,
)

IST = ZoneInfo("Asia/Kolkata")
REPO_ROOT = Path(__file__).resolve().parents[2]
SYNTH_SHA = "2" * 64

RELIANCE = InstrumentRecord(
    trading_symbol="RELIANCE",
    name="RELIANCE INDUSTRIES LTD",
    isin="INE002A01018",
    instrument_key="NSE_EQ|INE002A01018",
    exchange="NSE",
    segment="NSE_EQ",
    instrument_type="EQ",
    tick_size=10.0,
    lot_size=1,
    exchange_token="2885",
    source="https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz",
    downloaded_at="2026-12-31T14:00:00+00:00",
    cas_eligible=True,
    cas_eligible_status="eligible",
    tick_size_unit_status="unconfirmed",
)


def _candle_rows(day: date, *, start: time = time(9, 15), end: time = time(15, 25)) -> list[object]:
    rows: list[object] = []
    cur = datetime.combine(day, start, tzinfo=IST)
    stop = datetime.combine(day, end, tzinfo=IST)
    while cur <= stop:
        rows.append([cur.isoformat(), 100.0, 101.0, 99.0, 100.5, 500, 0])
        cur += timedelta(minutes=5)
    return rows


def _canonical_day(
    day: date,
    *,
    start: time = time(9, 15),
    end: time = time(15, 25),
    skip: set[time] | None = None,
    zero_volume_times: set[time] | None = None,
) -> list[CanonicalCandle]:
    excluded = skip or set()
    zv = zero_volume_times or set()
    cur = datetime.combine(day, start, tzinfo=IST)
    stop = datetime.combine(day, end, tzinfo=IST)
    out: list[CanonicalCandle] = []
    idx = 0
    while cur <= stop:
        t = cur.timetz().replace(tzinfo=None)
        if t not in excluded:
            utc_start = cur.astimezone(UTC)
            out.append(
                CanonicalCandle(
                    exchange="NSE",
                    segment="NSE_EQ",
                    instrument_key=RELIANCE.instrument_key,
                    trading_symbol=RELIANCE.trading_symbol,
                    interval="5m",
                    bar_start_utc=utc_start.isoformat(),
                    bar_end_utc=(utc_start + timedelta(minutes=5)).isoformat(),
                    exchange_local_date=day.isoformat(),
                    exchange_local_time=t.isoformat(),
                    original_source_timestamp=cur.isoformat(),
                    open=100.0,
                    high=101.0,
                    low=99.0,
                    close=100.5,
                    volume=0 if t in zv else 500,
                    open_interest=0,
                    session_class="continuous",
                    session_classification_version="2.0",
                    session_schedule_id="nse_eq_pre_cas_v2",
                    cas_eligible_status="not_eligible",
                    historical_cas_eligibility_status="NOT_APPLICABLE",
                    provider="upstox",
                    source_raw_sha256="a" * 64,
                    source_record_index=idx,
                    ingested_at_utc="2027-01-01T00:00:00+00:00",
                    corporate_action_adjustment_status="unconfirmed",
                    normalization_version="1.0",
                    quality_flags=("ZERO_VOLUME",) if t in zv else (),
                )
            )
        cur += timedelta(minutes=5)
        idx += 1
    return out


def _verified_snapshot(start: date, end: date, *, complete: bool = True) -> TradingCalendarSnapshot:
    src = CalendarSourceRef(
        source_id="synth_cal",
        source_url="https://example.invalid/synthetic-cal",
        title="Synthetic test calendar (NOT official NSE data)",
        circular_ref="SYNTH/CAL/01",
        published_on=date(2025, 12, 1),
        retrieved_at_utc="2027-01-01T00:00:00+00:00",
        covered_from=start,
        covered_to=end,
        exchange_segment="Capital Market",
        timezone="Asia/Kolkata",
        sha256=SYNTH_SHA if complete else None,
        review_status="verified" if complete else "pending_review",
    )
    return TradingCalendarSnapshot(
        exchange="NSE",
        segment="NSE_EQ",
        calendar_version="synth_v1",
        snapshot_id="synth_snap_v1",
        coverage_start=start,
        coverage_end=end,
        timezone="Asia/Kolkata",
        sources=(src,),
        schedule_windows=(
            ScheduleWindowRef(
                schedule_id="synth_regular_session",
                version="2.0",
                effective_from=start,
                effective_to=end,
                source_refs=("synth_cal",),
                continuous_start=time(9, 15),
                continuous_end=time(15, 25),
            ),
        ),
        day_rules={
            date(2026, 7, 2): CalendarDayRule(
                trading_date=date(2026, 7, 2),
                day_type=CalendarDayType.EXCHANGE_HOLIDAY.value,
                reason="Synthetic closed day",
                source_refs=("synth_cal",),
                is_verified=True,
            ),
        }
        if start <= date(2026, 7, 2) <= end
        else {},
        calendar_complete=complete,
        review_status="verified_complete" if complete else "partial",
    )


@pytest.mark.unit
def test_plan_backfill_chunks_respects_month_bounds_leap_year_and_floor() -> None:
    chunks = plan_backfill_chunks(date(2024, 1, 15), date(2024, 3, 10))
    assert [(c.from_date, c.to_date) for c in chunks] == [
        (date(2024, 1, 15), date(2024, 1, 31)),
        (date(2024, 2, 1), date(2024, 2, 29)),
        (date(2024, 3, 1), date(2024, 3, 10)),
    ]

    capped = plan_backfill_chunks(date(2026, 7, 1), date(2026, 7, 25), max_chunk_days=10)
    assert [(c.from_date, c.to_date) for c in capped] == [
        (date(2026, 7, 1), date(2026, 7, 10)),
        (date(2026, 7, 11), date(2026, 7, 20)),
        (date(2026, 7, 21), date(2026, 7, 25)),
    ]

    with pytest.raises(ValueError, match="provider floor"):
        plan_backfill_chunks(date(2021, 12, 31), date(2022, 1, 5))


@pytest.mark.unit
def test_backfill_resumes_idempotently_and_classifies_repeated_and_changed_deliveries(
    tmp_path: Path,
) -> None:
    calls: list[str] = []
    attempt_toggle = {"chunk2_fail": True, "chunk1_alt": False}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append(path)
        if path.endswith("/2026-07-02/2026-07-01"):
            rows = _candle_rows(date(2026, 7, 1))
            if attempt_toggle["chunk1_alt"]:
                rows[0] = ["2026-07-01T09:15:00+05:30", 101.0, 102.0, 99.0, 100.5, 555, 0]
            return httpx.Response(
                200,
                content=json.dumps({"status": "success", "data": {"candles": rows}}).encode(),
            )
        if path.endswith("/2026-07-04/2026-07-03"):
            if attempt_toggle["chunk2_fail"]:
                attempt_toggle["chunk2_fail"] = False
                return httpx.Response(503, content=b'{"errors":[{"message":"busy"}]}')
            rows = _candle_rows(date(2026, 7, 3))
            return httpx.Response(
                200,
                content=json.dumps({"status": "success", "data": {"candles": rows}}).encode(),
            )
        return httpx.Response(404)

    state_db = tmp_path / "canonical" / "backfill_state.sqlite3"
    sleeps: list[float] = []
    limiter = RollingRateLimiter(
        max_per_second=10,
        max_per_minute=100,
        max_per_30_minutes=500,
        clock_fn=lambda: 0.0,
        sleep_fn=sleeps.append,
    )
    with (
        UpstoxProvider(
            access_token=SecretValue("dummy-token-never-real"),
            max_retries=0,
            sleep_fn=sleeps.append,
            transport=httpx.MockTransport(handler),
        ) as provider,
        BackfillStateStore(state_db) as store,
    ):
        # Run 1: chunk 1 succeeds, chunk 2 fails retryably (interrupted mid-run).
        run1 = run_backfill(
            provider,
            state_store=store,
            output_dir=tmp_path,
            instrument_key=RELIANCE.instrument_key,
            symbol=RELIANCE.trading_symbol,
            interval="5m",
            from_date=date(2026, 7, 1),
            to_date=date(2026, 7, 4),
            max_chunk_days=2,
            instruments=[RELIANCE],
            rate_limiter=limiter,
            stop_on_retryable_failure=True,
        )
        assert run1.fetched_succeeded == 1
        assert run1.failed_retryable == 1
        assert run1.halted_early is True
        chunk1_sha = run1.chunks[0].last_raw_sha256
        assert (
            run1.chunks[0].delivery_classification == DeliveryClassification.INITIAL_DELIVERY.value
        )

        # Run 2 (resume): skips completed chunk 1, completes chunk 2.
        calls.clear()
        run2 = run_backfill(
            provider,
            state_store=store,
            output_dir=tmp_path,
            instrument_key=RELIANCE.instrument_key,
            symbol=RELIANCE.trading_symbol,
            interval="5m",
            from_date=date(2026, 7, 1),
            to_date=date(2026, 7, 4),
            max_chunk_days=2,
            instruments=[RELIANCE],
            rate_limiter=limiter,
        )
        assert len(calls) == 1
        assert run2.skipped_completed == 1
        assert run2.fetched_succeeded == 1

        # Run 3 (refetch identical): classified IDENTICAL_DELIVERY, raw bytes untouched.
        run3 = run_backfill(
            provider,
            state_store=store,
            output_dir=tmp_path,
            instrument_key=RELIANCE.instrument_key,
            symbol=RELIANCE.trading_symbol,
            interval="5m",
            from_date=date(2026, 7, 1),
            to_date=date(2026, 7, 2),
            max_chunk_days=2,
            instruments=[RELIANCE],
            rate_limiter=limiter,
            refetch_completed=True,
        )
        assert (
            run3.chunks[0].delivery_classification
            == DeliveryClassification.IDENTICAL_DELIVERY.value
        )
        assert run3.chunks[0].last_raw_sha256 == chunk1_sha

        # Run 4 (refetch changed payload): classified CHANGED_DELIVERY; both raw files preserved!
        attempt_toggle["chunk1_alt"] = True
        run4 = run_backfill(
            provider,
            state_store=store,
            output_dir=tmp_path,
            instrument_key=RELIANCE.instrument_key,
            symbol=RELIANCE.trading_symbol,
            interval="5m",
            from_date=date(2026, 7, 1),
            to_date=date(2026, 7, 2),
            max_chunk_days=2,
            instruments=[RELIANCE],
            rate_limiter=limiter,
            refetch_completed=True,
        )
        assert (
            run4.chunks[0].delivery_classification == DeliveryClassification.CHANGED_DELIVERY.value
        )
        assert run4.chunks[0].last_raw_sha256 != chunk1_sha
        hist_files = sorted((tmp_path / "raw" / "upstox" / "historical").glob("*.json"))
        assert len(hist_files) == 3  # original chunk1, chunk2, changed chunk1 (WORM preserved!)


@pytest.mark.unit
def test_backfill_halts_immediately_on_permanent_auth_failure_and_redacts_token(
    tmp_path: Path,
) -> None:
    secret = "super-secret-bearer-value-xyz"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, content=f'{{"errors":[{{"message":"bad {secret}"}}]}}'.encode())

    with (
        UpstoxProvider(
            access_token=SecretValue(secret),
            max_retries=2,
            transport=httpx.MockTransport(handler),
        ) as provider,
        BackfillStateStore(tmp_path / "state.sqlite3") as store,
    ):
        summary = run_backfill(
            provider,
            state_store=store,
            output_dir=tmp_path,
            instrument_key=RELIANCE.instrument_key,
            symbol=RELIANCE.trading_symbol,
            interval="5m",
            from_date=date(2026, 7, 1),
            to_date=date(2026, 7, 20),
            max_chunk_days=5,
            instruments=[RELIANCE],
        )
    assert summary.halted_early is True
    assert summary.failed_permanent == 1
    assert summary.chunks[0].status == ChunkStatus.FAILED_PERMANENT.value
    assert secret not in json.dumps(summary.to_dict())


@pytest.mark.unit
def test_completeness_strict_seven_point_gate_and_taxonomy(tmp_path: Path) -> None:
    snap = _verified_snapshot(date(2026, 7, 1), date(2026, 7, 3), complete=True)
    lifecycle = InstrumentLifecycle(
        instrument_key=RELIANCE.instrument_key,
        listing_date=date(2020, 1, 1),
        delisting_date=None,
        verified=True,
        source="SYNTHETIC TEST FIXTURE",
        source_sha256=SYNTH_SHA,
        retrieved_at_utc="2027-01-01T00:00:00+00:00",
    )
    candles_ok = _canonical_day(date(2026, 7, 1), zero_volume_times={time(10, 0)}) + _canonical_day(
        date(2026, 7, 3)
    )

    # All 7 conditions met -> COMPLETE (and zero-volume bar preserved, NOT missing!).
    ok_report = evaluate_completeness(
        instrument_key=RELIANCE.instrument_key,
        interval="5m",
        from_date=date(2026, 7, 1),
        to_date=date(2026, 7, 3),
        candles=candles_ok,
        calendar_snapshot=snap,
        lifecycle=lifecycle,
        duplicate_delivery_count=1,
    )
    assert ok_report.final_status == "COMPLETE"
    assert ok_report.expected_bar_count == 150
    assert ok_report.observed_valid_bar_count == 150
    assert ok_report.zero_volume_valid_bar_count == 1
    assert ok_report.missing_expected_bar_count == 0
    assert ok_report.completeness_ratio == 1.0
    assert ok_report.reason_counts[MissingBarReason.EXCHANGE_CLOSED.value] == 1
    assert ok_report.reason_counts[MissingBarReason.ZERO_VOLUME_VALID.value] == 1
    assert ok_report.reason_counts[MissingBarReason.DUPLICATE_DELIVERY.value] == 1

    # Deterministic JSON + CSV persistence with detached SHA-256 sidecar.
    json_path, csv_path = write_completeness_report(
        ok_report,
        json_path=tmp_path / "comp.json",
        csv_path=tmp_path / "comp.csv",
    )
    assert json_path is not None
    assert json_path.with_suffix(".json.sha256").is_file()
    assert csv_path is not None and "trading_date,day_type" in csv_path.read_text("utf-8")

    # Missing lifecycle -> NOT_ASSESSED (never COMPLETE).
    no_life = evaluate_completeness(
        instrument_key=RELIANCE.instrument_key,
        interval="5m",
        from_date=date(2026, 7, 1),
        to_date=date(2026, 7, 3),
        candles=candles_ok,
        calendar_snapshot=snap,
        lifecycle=None,
    )
    assert no_life.final_status == "NOT_ASSESSED"
    assert "INSTRUMENT_LIFECYCLE_UNVERIFIED" in no_life.blocking_reasons

    # Partial/incomplete calendar -> NOT_ASSESSED (never COMPLETE).
    partial_snap = _verified_snapshot(date(2026, 7, 1), date(2026, 7, 3), complete=False)
    no_cal = evaluate_completeness(
        instrument_key=RELIANCE.instrument_key,
        interval="5m",
        from_date=date(2026, 7, 1),
        to_date=date(2026, 7, 3),
        candles=candles_ok,
        calendar_snapshot=partial_snap,
        lifecycle=lifecycle,
    )
    assert no_cal.final_status == "NOT_ASSESSED"

    # Missing expected bar + quarantined bar -> INCOMPLETE.
    candles_gap = _canonical_day(date(2026, 7, 1), skip={time(10, 5)}) + _canonical_day(
        date(2026, 7, 3)
    )
    q_rec = QuarantineRecord(
        provider="upstox",
        source_raw_sha256="a" * 64,
        source_record_index=10,
        normalization_version="1.0",
        schema_version="1.0",
        instrument_key=RELIANCE.instrument_key,
        trading_symbol=RELIANCE.trading_symbol,
        interval="5m",
        original_source_timestamp="2026-07-01T10:05:00+05:30",
        bar_start_utc="2026-07-01T04:35:00+00:00",
        exchange_local_date="2026-07-01",
        exchange_local_time="10:05:00",
        session_class="continuous",
        session_classification_version="2.0",
        session_schedule_id="nse_eq_pre_cas_v2",
        cas_eligible_status="not_eligible",
        historical_cas_eligibility_status="NOT_APPLICABLE",
        corporate_action_adjustment_status="unconfirmed",
        outcome="quarantined",
        reason_codes=("INVALID_PRICE",),
        validation_messages=("Synthetic bad price",),
        raw_payload_json="[]",
        ingested_at_utc="2027-01-01T00:00:00+00:00",
    )
    inc = evaluate_completeness(
        instrument_key=RELIANCE.instrument_key,
        interval="5m",
        from_date=date(2026, 7, 1),
        to_date=date(2026, 7, 3),
        candles=candles_gap,
        calendar_snapshot=snap,
        lifecycle=lifecycle,
        quarantine_records=(q_rec,),
    )
    assert inc.final_status == "INCOMPLETE"
    assert inc.missing_expected_bar_count == 1
    assert inc.quarantined_record_count == 1
    assert inc.reason_counts[MissingBarReason.QUARANTINED.value] == 1
    assert "source_raw_artifact_sha256s" in inc.to_dict()
    assert "evidence_manifest_hashes" not in inc.to_dict()

    # Outside instrument lifetime -> zero expected bars fabricated.
    pre_ipo = evaluate_completeness(
        instrument_key=RELIANCE.instrument_key,
        interval="5m",
        from_date=date(2019, 12, 30),
        to_date=date(2019, 12, 31),
        candles=(),
        calendar_snapshot=_verified_snapshot(date(2019, 12, 30), date(2019, 12, 31)),
        lifecycle=lifecycle,
    )
    assert pre_ipo.expected_bar_count == 0
    assert pre_ipo.reason_counts[MissingBarReason.OUTSIDE_INSTRUMENT_LIFETIME.value] == 2


@pytest.mark.unit
def test_tick_size_unit_unconfirmed_blocks_implicit_conversion() -> None:
    assert RELIANCE.tick_size == 10.0
    assert RELIANCE.tick_size_unit_status == "unconfirmed"
    with pytest.raises(ValueError, match="unconfirmed"):
        require_verified_tick_size_unit(RELIANCE)


@pytest.mark.unit
def test_rolling_rate_limiter_waits_and_no_data_chunk_recorded() -> None:
    now = {"t": 0.0}
    sleeps: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now["t"] += seconds

    limiter = RollingRateLimiter(
        max_per_second=2,
        max_per_minute=10,
        max_per_30_minutes=100,
        clock_fn=lambda: now["t"],
        sleep_fn=fake_sleep,
    )
    assert limiter.acquire() == 0.0
    assert limiter.acquire() == 0.0
    waited = limiter.acquire()
    assert waited == pytest.approx(1.0)
    assert sleeps == [pytest.approx(1.0)]


@pytest.mark.integration
def test_report_completeness_cli_offline_fails_closed_with_partial_calendar(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "empty.sqlite3"
    db_path.write_bytes(b"")
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "report_completeness.py"),
            "--instrument-key",
            RELIANCE.instrument_key,
            "--from-date",
            "2027-10-28",
            "--to-date",
            "2027-10-30",
            "--db-path",
            str(db_path),
            "--calendar-snapshot",
            str(REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2027_v1_partial.json"),
            "--output-json",
            str(tmp_path / "out.json"),
            "--output-csv",
            str(tmp_path / "out.csv"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    # A pending Muhurat session cannot be treated as a missing regular session.
    assert payload["final_status"] == "NOT_ASSESSED"
    assert "INSTRUMENT_LIFECYCLE_UNVERIFIED" in payload["blocking_reasons"]
    assert any("PENDING_SESSION_DATES" in r for r in payload["blocking_reasons"])
    assert (tmp_path / "out.json.sha256").is_file()
    assert (tmp_path / "out.csv").is_file()


@pytest.mark.integration
def test_backfill_cli_dry_run_offline() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "backfill_history.py"),
            "--instrument-key",
            RELIANCE.instrument_key,
            "--from-date",
            "2026-10-01",
            "--to-date",
            "2026-12-31",
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    parsed = json.loads(proc.stdout)
    assert parsed["mode"] == "dry_run"
    assert parsed["chunk_count"] == 3


@pytest.mark.unit
def test_closed_date_canonical_observations_block_complete() -> None:
    snap = _verified_snapshot(date(2026, 7, 1), date(2026, 7, 3), complete=True)
    lifecycle = InstrumentLifecycle(
        instrument_key=RELIANCE.instrument_key,
        listing_date=date(2020, 1, 1),
        verified=True,
        source="SYNTHETIC TEST FIXTURE",
        source_sha256=SYNTH_SHA,
        retrieved_at_utc="2027-01-01T00:00:00+00:00",
    )
    candles = (
        _canonical_day(date(2026, 7, 1))
        + _canonical_day(date(2026, 7, 2))
        + _canonical_day(date(2026, 7, 3))
    )
    report = evaluate_completeness(
        instrument_key=RELIANCE.instrument_key,
        interval="5m",
        from_date=date(2026, 7, 1),
        to_date=date(2026, 7, 3),
        candles=candles,
        calendar_snapshot=snap,
        lifecycle=lifecycle,
    )
    assert report.final_status == "INCOMPLETE"
    assert any("CANONICAL_OBSERVATIONS_ON_CLOSED_DATE" in r for r in report.blocking_reasons)


@pytest.mark.unit
def test_lifecycle_identity_and_unknown_listing_boundary_block_complete() -> None:
    snap = _verified_snapshot(date(2026, 7, 1), date(2026, 7, 3), complete=True)
    candles = _canonical_day(date(2026, 7, 1)) + _canonical_day(date(2026, 7, 3))
    mismatched = InstrumentLifecycle(
        instrument_key="NSE_EQ|INE999Z01010",
        listing_date=date(2020, 1, 1),
        verified=True,
        source="SYNTHETIC TEST FIXTURE",
        source_sha256=SYNTH_SHA,
        retrieved_at_utc="2027-01-01T00:00:00+00:00",
    )
    mismatch_report = evaluate_completeness(
        instrument_key=RELIANCE.instrument_key,
        interval="5m",
        from_date=date(2026, 7, 1),
        to_date=date(2026, 7, 3),
        candles=candles,
        calendar_snapshot=snap,
        lifecycle=mismatched,
    )
    assert mismatch_report.final_status != "COMPLETE"
    assert any("LIFECYCLE_INSTRUMENT_KEY_MISMATCH" in r for r in mismatch_report.blocking_reasons)

    unknown_listing = InstrumentLifecycle(
        instrument_key=RELIANCE.instrument_key,
        listing_date=None,
        delisting_date=date(2027, 1, 1),
        verified=True,
        source="SYNTHETIC TEST FIXTURE",
        source_sha256=SYNTH_SHA,
        retrieved_at_utc="2027-01-01T00:00:00+00:00",
    )
    unknown_report = evaluate_completeness(
        instrument_key=RELIANCE.instrument_key,
        interval="5m",
        from_date=date(2026, 7, 1),
        to_date=date(2026, 7, 3),
        candles=candles,
        calendar_snapshot=snap,
        lifecycle=unknown_listing,
    )
    assert unknown_report.final_status == "NOT_ASSESSED"
    assert "LIFECYCLE_BOUNDARY_NOT_ASSESSED" in unknown_report.blocking_reasons


@pytest.mark.unit
def test_unexpected_in_session_grid_observations_block_complete() -> None:
    snap = _verified_snapshot(date(2026, 7, 1), date(2026, 7, 3), complete=True)
    lifecycle = InstrumentLifecycle(
        instrument_key=RELIANCE.instrument_key,
        listing_date=date(2020, 1, 1),
        verified=True,
        source="SYNTHETIC TEST FIXTURE",
        source_sha256=SYNTH_SHA,
        retrieved_at_utc="2027-01-01T00:00:00+00:00",
    )
    candles = (
        _canonical_day(date(2026, 7, 1))
        + _canonical_day(date(2026, 7, 1), start=time(15, 30), end=time(15, 30))
        + _canonical_day(date(2026, 7, 3))
    )
    report = evaluate_completeness(
        instrument_key=RELIANCE.instrument_key,
        interval="5m",
        from_date=date(2026, 7, 1),
        to_date=date(2026, 7, 3),
        candles=candles,
        calendar_snapshot=snap,
        lifecycle=lifecycle,
    )
    assert report.final_status == "INCOMPLETE"
    assert any("UNEXPECTED_CANONICAL_OBSERVATIONS" in r for r in report.blocking_reasons)


@pytest.mark.unit
def test_no_data_status_does_not_mask_other_blocking_reasons() -> None:
    from types import SimpleNamespace

    snap = _verified_snapshot(date(2026, 7, 1), date(2026, 7, 3), complete=True)
    no_data_chunk = SimpleNamespace(
        instrument_key=RELIANCE.instrument_key,
        interval="5m",
        from_date="2026-07-01",
        to_date="2026-07-03",
        status="SUCCEEDED_NO_DATA",
        last_raw_sha256="a" * 64,
    )
    report = evaluate_completeness(
        instrument_key=RELIANCE.instrument_key,
        interval="5m",
        from_date=date(2026, 7, 1),
        to_date=date(2026, 7, 3),
        candles=(),
        calendar_snapshot=snap,
        lifecycle=None,
        chunks=(no_data_chunk,),
    )
    # The verified session was successfully queried and the provider returned no bars.
    # That is an incomplete acquisition result, even though lifecycle provenance is absent.
    assert report.final_status == "INCOMPLETE"
    assert "INSTRUMENT_LIFECYCLE_UNVERIFIED" in report.blocking_reasons
    assert report.missing_expected_bar_count == report.expected_bar_count


@pytest.mark.integration
def test_completeness_cli_loads_lifecycle_and_writes_csv_without_json(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "empty.sqlite3"
    db_path.write_bytes(b"")
    lifecycle_path = tmp_path / "lifecycle.json"
    lifecycle_path.write_text(
        json.dumps(
            {
                "instrument_key": RELIANCE.instrument_key,
                "listing_date": "2000-01-01",
                "delisting_date": None,
                "verified": True,
                "source": "https://example.invalid/synthetic-listing-evidence",
                "source_sha256": "c" * 64,
                "retrieved_at_utc": "2027-01-01T00:00:00+00:00",
                "identity_changes": [],
            }
        ),
        encoding="utf-8",
    )
    csv_path = tmp_path / "only.csv"
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "report_completeness.py"),
            "--instrument-key",
            RELIANCE.instrument_key,
            "--from-date",
            "2026-07-01",
            "--to-date",
            "2026-07-01",
            "--db-path",
            str(db_path),
            "--calendar-snapshot",
            str(REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2026_v1.json"),
            "--lifecycle-json",
            str(lifecycle_path),
            "--output-csv",
            str(csv_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["lifecycle_verified"] is True
    assert (csv_path).is_file()
    assert "trading_date,day_type" in csv_path.read_text(encoding="utf-8")


@pytest.mark.unit
def test_completeness_accounts_for_closing_auction_bars_separately() -> None:
    trading_day = date(2026, 11, 8)
    src = CalendarSourceRef(
        source_id="synth_muhurat",
        source_url="https://example.invalid/synthetic-muhurat",
        title="Synthetic Muhurat schedule (NOT official NSE data)",
        circular_ref="SYNTH/MUHURAT/01",
        published_on=date(2026, 1, 1),
        retrieved_at_utc="2027-01-01T00:00:00+00:00",
        covered_from=trading_day,
        covered_to=trading_day,
        exchange_segment="Capital Market",
        timezone="Asia/Kolkata",
        sha256=SYNTH_SHA,
        review_status="verified",
    )
    snapshot = TradingCalendarSnapshot(
        exchange="NSE",
        segment="NSE_EQ",
        calendar_version="synth_muhurat_v1",
        snapshot_id="synth_muhurat_v1",
        coverage_start=trading_day,
        coverage_end=trading_day,
        timezone="Asia/Kolkata",
        sources=(src,),
        schedule_windows=(
            ScheduleWindowRef(
                schedule_id="synth_regular_muhurat",
                version="2.0",
                effective_from=trading_day,
                effective_to=trading_day,
                source_refs=("synth_muhurat",),
                continuous_start=time(14, 20),
                continuous_end=time(15, 25),
                cas_continuous_start=time(14, 20),
                cas_continuous_end=time(15, 10),
                closing_auction_start=time(15, 15),
                closing_auction_end=time(15, 30),
                closing_auction_wall_window="15:15-15:35 IST",
            ),
        ),
        day_rules={
            trading_day: CalendarDayRule(
                trading_date=trading_day,
                day_type=CalendarDayType.MUHURAT_SESSION.value,
                reason="Synthetic Muhurat schedule test",
                source_refs=("synth_muhurat",),
                continuous_start=time(14, 20),
                continuous_end=time(15, 25),
                cas_continuous_start=time(14, 20),
                cas_continuous_end=time(15, 10),
                closing_auction_start=time(15, 15),
                closing_auction_end=time(15, 30),
                closing_auction_wall_window="15:15-15:35 IST",
                expected_schedule_id="synth_muhurat_day",
                is_verified=True,
            ),
        },
        calendar_complete=True,
        review_status="verified_complete",
    )
    lifecycle = InstrumentLifecycle(
        instrument_key=RELIANCE.instrument_key,
        listing_date=date(2000, 1, 1),
        verified=True,
        source="SYNTHETIC TEST FIXTURE",
        source_sha256=SYNTH_SHA,
        retrieved_at_utc="2027-01-01T00:00:00+00:00",
    )
    continuous = _canonical_day(trading_day, start=time(14, 20), end=time(15, 10))
    cas = [
        replace(candle, session_class="closing_auction")
        for candle in _canonical_day(trading_day, start=time(15, 15), end=time(15, 30))
    ]
    report = evaluate_completeness(
        instrument_key=RELIANCE.instrument_key,
        interval="5m",
        from_date=trading_day,
        to_date=trading_day,
        candles=tuple(continuous + cas),
        calendar_snapshot=snapshot,
        lifecycle=lifecycle,
        cas_eligible=True,
        cas_eligible_as_of_date=trading_day,
    )
    row = report.sessions[0]
    assert report.final_status == "COMPLETE"
    assert report.expected_bar_count == 15
    assert report.observed_valid_bar_count == 15
    assert report.expected_closing_auction_bar_count == 4
    assert report.observed_valid_closing_auction_bar_count == 4
    assert report.missing_closing_auction_bar_count == 0
    assert row.expected_continuous_bars == 11
    assert row.expected_closing_auction_bars == 4
    assert row.missing_closing_auction_bars == 0

    unknown_cas = evaluate_completeness(
        instrument_key=RELIANCE.instrument_key,
        interval="5m",
        from_date=trading_day,
        to_date=trading_day,
        candles=tuple(continuous + cas),
        calendar_snapshot=snapshot,
        lifecycle=lifecycle,
        cas_eligible=True,
    )
    assert unknown_cas.final_status == "NOT_ASSESSED"
    assert unknown_cas.sessions[0].cas_eligibility_status == "NOT_ASSESSED"
    assert unknown_cas.sessions[0].unassessed_cas_observation_count == 4
    assert unknown_cas.expected_closing_auction_bar_count == 0
