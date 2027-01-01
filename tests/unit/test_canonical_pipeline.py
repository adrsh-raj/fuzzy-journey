"""Unit tests for Phase 2 canonical normalization, quarantine, CAS v2.0, and SQLite idempotency."""

from __future__ import annotations

import hashlib
import json
import math
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from fuzzy_journey.data.canonical import (
    CANONICAL_SCHEMA_VERSION,
    DEFAULT_NORMALIZATION_VERSION,
    RawArtifactVerificationError,
    RowOutcome,
    load_phase1_manifest,
    normalize_raw_artifact,
    resolve_and_verify_raw_artifact,
)
from fuzzy_journey.data.storage import SQLiteCanonicalStore
from fuzzy_journey.data.validation import ExchangeCalendar

IST = ZoneInfo("Asia/Kolkata")
FIXED_INGEST = "2027-01-01T05:00:00+00:00"
SYMBOL = "RELIANCE"
KEY = "NSE_EQ|INE002A01018"
ENDPOINT_TEMPLATE = (
    "/v3/historical-candle/{instrument_key}/minutes/{interval}/{to_date}/{from_date}"
)


def _write_phase1_fixture(
    data_dir: Path,
    rows: list[object],
    *,
    from_date: str = "2026-12-07",
    to_date: str = "2026-12-07",
    cas_eligible: bool | None = True,
    cas_status: str = "eligible",
    cas_as_of: str | None = "2026-12-07",
    raw_name: str = "sample.json",
    manifest_name: str = "sample_manifest.json",
    manifest_sha_override: str | None = None,
    raw_rel_override: str | None = None,
) -> tuple[Path, Path, bytes]:
    raw_rel = f"raw/upstox/historical/{raw_name}"
    raw_path = data_dir / raw_rel
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    raw_bytes = json.dumps({"status": "success", "data": {"candles": rows}}).encode("utf-8")
    raw_path.write_bytes(raw_bytes)
    sha = manifest_sha_override or hashlib.sha256(raw_bytes).hexdigest()
    manifest_payload: dict[str, object] = {
        "provider": "upstox",
        "api_version": "v3",
        "endpoint_identifier": ENDPOINT_TEMPLATE,
        "instrument_key": KEY,
        "symbol": SYMBOL,
        "interval": "5m",
        "from_date": from_date,
        "to_date": to_date,
        "retrieved_at_utc": "2026-12-31T15:00:00+00:00",
        "exchange_timezone": "Asia/Kolkata",
        "record_count": len(rows),
        "sha256": sha,
        "schema_version": "1.0",
        "corporate_action_adjustment_status": "unconfirmed",
        "provenance": "Unit test fixture; private research only.",
        "raw_file_path": raw_rel_override or raw_rel,
        "cas_eligible_at_retrieval": cas_eligible,
        "cas_eligible_status": cas_status,
        "cas_eligible_as_of_date": cas_as_of,
    }
    manifest_path = data_dir / "manifests" / manifest_name
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest_payload, indent=2), encoding="utf-8")
    return manifest_path, raw_path, raw_bytes


def _ist_session_rows(
    day: date,
    *,
    start: time = time(9, 15),
    end: time = time(15, 25),
    skip: set[time] | None = None,
    volume: int = 1000,
) -> list[object]:
    excluded = skip or set()
    rows: list[object] = []
    cur = datetime.combine(day, start, tzinfo=IST)
    stop = datetime.combine(day, end, tzinfo=IST)
    while cur <= stop:
        if cur.timetz().replace(tzinfo=None) not in excluded:
            rows.append([cur.isoformat(), 100.0, 101.0, 99.0, 100.5, volume, 0])
        cur += timedelta(minutes=5)
    return rows


@pytest.mark.unit
def test_utc_and_ist_timestamp_normalization_and_bar_end_convention(tmp_path: Path) -> None:
    rows: list[object] = [
        ["2026-12-07T09:15:00+05:30", 100.0, 101.0, 99.0, 100.5, 500],
        # Same exchange moment supplied directly in UTC (+00:00) for 09:20 IST.
        ["2026-12-07T03:50:00+00:00", 100.5, 101.5, 100.0, 101.0, 600],
    ]
    manifest_path, _, _ = _write_phase1_fixture(tmp_path, rows)
    source = load_phase1_manifest(manifest_path, data_dir=tmp_path)
    raw = resolve_and_verify_raw_artifact(source, data_dir=tmp_path)
    batch = normalize_raw_artifact(source, raw, ingested_at_utc=FIXED_INGEST)

    assert len(batch.accepted_candles) == 2
    first, second = batch.accepted_candles
    assert first.bar_start_utc == "2026-12-07T03:45:00+00:00"
    assert first.bar_end_utc == "2026-12-07T03:50:00+00:00"
    assert first.exchange_local_date == "2026-12-07"
    assert first.exchange_local_time == "09:15:00"
    assert first.original_source_timestamp == "2026-12-07T09:15:00+05:30"
    assert first.quality_flags == ()

    assert second.bar_start_utc == "2026-12-07T03:50:00+00:00"
    assert second.bar_end_utc == "2026-12-07T03:55:00+00:00"
    assert second.exchange_local_date == "2026-12-07"
    assert second.exchange_local_time == "09:20:00"
    assert second.original_source_timestamp == "2026-12-07T03:50:00+00:00"
    assert "NON_EXCHANGE_SOURCE_OFFSET" in second.quality_flags


@pytest.mark.unit
def test_pre_cas_legacy_cas_and_revised_cas_separation(tmp_path: Path) -> None:
    # 1. Pre-CAS (2026-07-31): full 75 continuous bars even with later BOD flag.
    pre_rows = _ist_session_rows(date(2026, 7, 31))
    mp1, _, _ = _write_phase1_fixture(
        tmp_path,
        pre_rows,
        from_date="2026-07-31",
        to_date="2026-07-31",
        cas_as_of="2026-12-31",
        raw_name="pre.json",
        manifest_name="pre.json",
    )
    src1 = load_phase1_manifest(mp1, data_dir=tmp_path)
    b1 = normalize_raw_artifact(
        src1,
        resolve_and_verify_raw_artifact(src1, data_dir=tmp_path),
        ingested_at_utc=FIXED_INGEST,
        calendar=ExchangeCalendar(calendar_complete=True),
    )
    assert b1.continuous_accepted == 75
    assert b1.closing_auction_accepted == 0
    assert b1.quarantine_records == ()
    assert b1.historical_cas_eligibility_status == "NOT_APPLICABLE"
    assert b1.session_schedule_ids == ("nse_eq_pre_cas_v2",)
    assert b1.coverage_status == "COMPLETE"

    # 2. Legacy CAS (2026-12-04, same-date confirmed eligible): 72 continuous + 3 closing_auction.
    leg_rows = [
        *_ist_session_rows(date(2026, 12, 4), start=time(9, 15), end=time(15, 10)),
        ["2026-12-04T15:15:00+05:30", 100.0, 100.0, 100.0, 100.0, 0],
        ["2026-12-04T15:20:00+05:30", 100.0, 100.0, 100.0, 100.0, 0],
        ["2026-12-04T15:25:00+05:30", 100.0, 101.0, 100.0, 101.0, 5000],
    ]
    mp2, _, _ = _write_phase1_fixture(
        tmp_path,
        leg_rows,
        from_date="2026-12-04",
        to_date="2026-12-04",
        cas_as_of="2026-12-04",
        raw_name="leg.json",
        manifest_name="leg.json",
    )
    src2 = load_phase1_manifest(mp2, data_dir=tmp_path)
    b2 = normalize_raw_artifact(
        src2,
        resolve_and_verify_raw_artifact(src2, data_dir=tmp_path),
        ingested_at_utc=FIXED_INGEST,
        calendar=ExchangeCalendar(calendar_complete=True),
    )
    assert b2.continuous_accepted == 72
    assert b2.closing_auction_accepted == 3
    assert b2.zero_volume_accepted == 2
    assert b2.missing_continuous_intervals == ()
    assert b2.missing_closing_auction_intervals == ("2026-12-04T15:30:00+05:30",)
    assert b2.coverage_status == "INCOMPLETE"

    # 3. Revised CAS (2026-12-07, confirmed eligible): 75 continuous + 2 closing_auction.
    rev_rows = [
        *_ist_session_rows(date(2026, 12, 7), start=time(9, 15), end=time(15, 25)),
        ["2026-12-07T15:30:00+05:30", 100.5, 100.5, 100.5, 100.5, 0],
        ["2026-12-07T15:35:00+05:30", 100.5, 102.0, 100.5, 102.0, 9000],
    ]
    mp3, _, _ = _write_phase1_fixture(
        tmp_path,
        rev_rows,
        from_date="2026-12-07",
        to_date="2026-12-07",
        cas_as_of="2026-12-07",
        raw_name="rev.json",
        manifest_name="rev.json",
    )
    src3 = load_phase1_manifest(mp3, data_dir=tmp_path)
    b3 = normalize_raw_artifact(
        src3,
        resolve_and_verify_raw_artifact(src3, data_dir=tmp_path),
        ingested_at_utc=FIXED_INGEST,
        calendar=ExchangeCalendar(calendar_complete=True),
    )
    assert b3.continuous_accepted == 75
    assert b3.closing_auction_accepted == 2
    assert b3.coverage_status == "COMPLETE"
    assert {c.session_class for c in b3.accepted_candles} == {"continuous", "closing_auction"}


@pytest.mark.unit
def test_unconfirmed_historical_cas_quarantines_differing_window_and_preserves_uncertainty(
    tmp_path: Path,
) -> None:
    rows: list[object] = [
        *_ist_session_rows(date(2026, 12, 4), start=time(9, 15), end=time(15, 10)),
        ["2026-12-04T15:15:00+05:30", 100.0, 100.0, 100.0, 100.0, 0],
        ["2026-12-04T15:20:00+05:30", 100.0, 100.0, 100.0, 100.0, 0],
        ["2026-12-04T15:25:00+05:30", 100.0, 101.0, 100.0, 101.0, 5000],
    ]
    mp, _, _ = _write_phase1_fixture(
        tmp_path,
        rows,
        from_date="2026-12-04",
        to_date="2026-12-04",
        cas_eligible=True,
        cas_as_of="2026-12-31",  # Later snapshot must NOT confirm historical Dec 4.
    )
    src = load_phase1_manifest(mp, data_dir=tmp_path)
    batch = normalize_raw_artifact(
        src,
        resolve_and_verify_raw_artifact(src, data_dir=tmp_path),
        ingested_at_utc=FIXED_INGEST,
    )
    assert batch.continuous_accepted == 72
    assert batch.closing_auction_accepted == 0
    assert len(batch.quarantine_records) == 3
    assert batch.historical_cas_eligibility_status == "NOT_ASSESSED"
    assert batch.coverage_status == "NOT_ASSESSED"
    for q in batch.quarantine_records:
        assert q.outcome == RowOutcome.QUARANTINED.value
        assert q.reason_codes == ("UNCONFIRMED_CAS_WINDOW_NOT_ASSESSED",)
        assert q.session_class == "unclassified_extended"
        assert q.historical_cas_eligibility_status == "NOT_ASSESSED"
        assert q.source_raw_sha256 == src.raw_sha256
        assert q.raw_payload_json


@pytest.mark.unit
def test_invalid_ohlc_malformed_rows_quarantined_with_full_provenance(tmp_path: Path) -> None:
    rows: list[object] = [
        ["2026-12-07T09:15:00+05:30", 100.0, 101.0, 99.0, 100.5, 100],  # valid
        ["2026-12-07T09:20:00+05:30", 100.0, 99.0, 98.0, 99.5, 100],  # high < open
        ["2026-12-07T09:25:00+05:30", math.nan, 101.0, 99.0, 100.0, 100],  # NaN
        ["2026-12-07T09:30:00+05:30", 100.0, 101.0, 99.0, 100.0, -5],  # negative vol
        ["2026-12-07T09:35:00", 100.0, 101.0, 99.0, 100.0, 10],  # naive ts
        ["2026-12-07T09:42:00+05:30", 100.0, 101.0, 99.0, 100.0, 10],  # off-grid
        ["bad-short-row"],  # malformed
    ]
    mp, _, _ = _write_phase1_fixture(tmp_path, rows)
    src = load_phase1_manifest(mp, data_dir=tmp_path)
    batch = normalize_raw_artifact(
        src,
        resolve_and_verify_raw_artifact(src, data_dir=tmp_path),
        ingested_at_utc=FIXED_INGEST,
    )
    assert len(batch.accepted_candles) == 1
    assert len(batch.quarantine_records) == 6
    by_idx = {q.source_record_index: q for q in batch.quarantine_records}
    assert "HIGH_BELOW_OPEN_CLOSE" in by_idx[1].reason_codes
    assert "INVALID_PRICE" in by_idx[2].reason_codes
    assert "INVALID_VOLUME" in by_idx[3].reason_codes
    assert "MISSING_TIMEZONE" in by_idx[4].reason_codes
    assert "OFF_INTERVAL_BOUNDARY" in by_idx[5].reason_codes
    assert "MALFORMED_ROW" in by_idx[6].reason_codes
    for idx, q in by_idx.items():
        assert q.source_raw_sha256 == src.raw_sha256
        assert q.source_record_index == idx
        assert q.instrument_key == KEY
        assert q.validation_messages
        assert q.raw_payload_json


@pytest.mark.unit
def test_zero_volume_and_outlier_preserved_with_review_flags(tmp_path: Path) -> None:
    rows: list[object] = [
        ["2026-12-07T09:15:00+05:30", 100.0, 100.0, 100.0, 100.0, 0],  # zero vol
        ["2026-12-07T09:20:00+05:30", 100.0, 125.0, 99.0, 120.0, 5000],  # 26% range > 20%
    ]
    mp, _, _ = _write_phase1_fixture(tmp_path, rows)
    src = load_phase1_manifest(mp, data_dir=tmp_path)
    batch = normalize_raw_artifact(
        src,
        resolve_and_verify_raw_artifact(src, data_dir=tmp_path),
        ingested_at_utc=FIXED_INGEST,
    )
    assert len(batch.accepted_candles) == 2
    assert batch.quarantine_records == ()
    assert batch.zero_volume_accepted == 1
    assert batch.outlier_flagged_accepted == 1
    assert "ZERO_VOLUME" in batch.accepted_candles[0].quality_flags
    assert "HIGH_INTRABAR_RANGE_OUTLIER" in batch.accepted_candles[1].quality_flags


@pytest.mark.unit
def test_in_batch_identical_and_conflicting_duplicates(tmp_path: Path) -> None:
    rows: list[object] = [
        ["2026-12-07T09:15:00+05:30", 100.0, 101.0, 99.0, 100.5, 500],
        ["2026-12-07T09:15:00+05:30", 100.0, 101.0, 99.0, 100.5, 500],  # identical dup
        ["2026-12-07T09:20:00+05:30", 100.0, 101.0, 99.0, 100.5, 500],
        ["2026-12-07T09:20:00+05:30", 100.0, 103.0, 99.0, 102.0, 700],  # conflicting dup
    ]
    mp, _, _ = _write_phase1_fixture(tmp_path, rows)
    src = load_phase1_manifest(mp, data_dir=tmp_path)
    batch = normalize_raw_artifact(
        src,
        resolve_and_verify_raw_artifact(src, data_dir=tmp_path),
        ingested_at_utc=FIXED_INGEST,
    )
    assert len(batch.accepted_candles) == 1
    assert batch.in_batch_duplicates_unchanged == 1
    assert batch.in_batch_source_conflicts == 2
    assert len(batch.quarantine_records) == 2
    assert all(q.outcome == RowOutcome.SOURCE_CONFLICT.value for q in batch.quarantine_records)
    assert all(
        q.reason_codes == ("CONFLICTING_DUPLICATE_TIMESTAMP",) for q in batch.quarantine_records
    )


@pytest.mark.unit
def test_missing_intervals_missing_trading_days_and_known_trading_dates(tmp_path: Path) -> None:
    tue = date(2026, 12, 8)
    wed = date(2026, 12, 9)
    thu = date(2026, 12, 10)
    rows: list[object] = [
        *_ist_session_rows(tue, skip={time(10, 0)}),
        ["2026-12-09T09:15:00+05:30", 100.0, 101.0, 99.0, 100.5, 100],  # omitted weekday
    ]
    mp, _, _ = _write_phase1_fixture(
        tmp_path,
        rows,
        from_date="2026-12-08",
        to_date="2026-12-10",
        cas_eligible=False,
        cas_status="not_eligible",
        cas_as_of=None,
    )
    src = load_phase1_manifest(mp, data_dir=tmp_path)
    batch = normalize_raw_artifact(
        src,
        resolve_and_verify_raw_artifact(src, data_dir=tmp_path),
        ingested_at_utc=FIXED_INGEST,
        calendar=ExchangeCalendar(known_trading_dates=frozenset({tue, thu})),
        historical_cas_eligibility_confirmed=True,
    )
    assert batch.missing_continuous_intervals == ("2026-12-08T10:00:00+05:30",)
    assert batch.missing_trading_dates == ("2026-12-10",)
    assert batch.coverage_status == "INCOMPLETE"
    assert len(batch.quarantine_records) == 1
    assert batch.quarantine_records[0].original_source_timestamp == "2026-12-09T09:15:00+05:30"
    assert "OUTSIDE_REGULAR_SESSION" in batch.quarantine_records[0].reason_codes
    assert wed.isoformat() == "2026-12-09"


@pytest.mark.unit
def test_raw_checksum_mismatch_and_path_traversal_refused(tmp_path: Path) -> None:
    rows: list[object] = [["2026-12-07T09:15:00+05:30", 100.0, 101.0, 99.0, 100.5, 100]]
    mp_bad_sha, _, _ = _write_phase1_fixture(
        tmp_path,
        rows,
        manifest_sha_override="0" * 64,
        raw_name="badsha.json",
        manifest_name="badsha.json",
    )
    src_bad_sha = load_phase1_manifest(mp_bad_sha, data_dir=tmp_path)
    with pytest.raises(RawArtifactVerificationError, match="SHA256 mismatch"):
        resolve_and_verify_raw_artifact(src_bad_sha, data_dir=tmp_path)

    mp_escape, _, _ = _write_phase1_fixture(
        tmp_path,
        rows,
        raw_rel_override="../outside.json",
        raw_name="escape.json",
        manifest_name="escape.json",
    )
    src_escape = load_phase1_manifest(mp_escape, data_dir=tmp_path)
    with pytest.raises(RawArtifactVerificationError, match="escapes configured data directory"):
        resolve_and_verify_raw_artifact(src_escape, data_dir=tmp_path)


@pytest.mark.unit
def test_sqlite_idempotency_conflict_versioning_and_rollback(tmp_path: Path) -> None:
    db_path = tmp_path / "canonical" / "test.sqlite3"
    rows1: list[object] = [
        ["2026-12-07T09:15:00+05:30", 100.0, 101.0, 99.0, 100.5, 500],
        ["2026-12-07T09:20:00+05:30", 100.5, 102.0, 100.0, 101.0, 600],
    ]
    mp1, _, _ = _write_phase1_fixture(tmp_path, rows1, raw_name="r1.json", manifest_name="m1.json")
    src1 = load_phase1_manifest(mp1, data_dir=tmp_path)
    b1 = normalize_raw_artifact(
        src1,
        resolve_and_verify_raw_artifact(src1, data_dir=tmp_path),
        ingested_at_utc=FIXED_INGEST,
    )

    with SQLiteCanonicalStore(db_path) as store:
        # 1. First write inserts 2 rows.
        s1 = store.ingest_batch(b1)
        assert s1.accepted_inserted == 2
        assert s1.duplicate_unchanged == 0
        assert s1.source_conflicts == 0

        # 2. Identical replay is unchanged no-op (no duplicate canonical rows).
        s2 = store.ingest_batch(b1)
        assert s2.accepted_inserted == 0
        assert s2.duplicate_unchanged == 2
        assert s2.source_conflicts == 0
        assert len(store.fetch_canonical_candles()) == 2

        # 3. Conflicting value from a different raw artifact preserves existing row & quarantines.
        rows_conflict: list[object] = [
            ["2026-12-07T09:15:00+05:30", 100.0, 105.0, 99.0, 104.0, 999],
        ]
        mp_c, _, _ = _write_phase1_fixture(
            tmp_path, rows_conflict, raw_name="rc.json", manifest_name="mc.json"
        )
        src_c = load_phase1_manifest(mp_c, data_dir=tmp_path)
        bc = normalize_raw_artifact(
            src_c,
            resolve_and_verify_raw_artifact(src_c, data_dir=tmp_path),
            ingested_at_utc=FIXED_INGEST,
        )
        sc = store.ingest_batch(bc)
        assert sc.accepted_inserted == 0
        assert sc.source_conflicts == 1
        stored = store.fetch_canonical_candles()
        assert len(stored) == 2
        assert stored[0].close == 100.5  # Original row untouched!
        conflicts = store.fetch_quarantine_records(outcome="source_conflict")
        assert len(conflicts) == 1
        assert conflicts[0].reason_codes == ("SOURCE_VALUE_CONFLICT",)

        # 4. Explicit new normalization_version inserts separately without overwriting v1.0.
        b_v2 = normalize_raw_artifact(
            src1,
            resolve_and_verify_raw_artifact(src1, data_dir=tmp_path),
            ingested_at_utc=FIXED_INGEST,
            normalization_version="2.0",
        )
        sv2 = store.ingest_batch(b_v2)
        assert sv2.accepted_inserted == 2
        assert len(store.fetch_canonical_candles(normalization_version="1.0")) == 2
        assert len(store.fetch_canonical_candles(normalization_version="2.0")) == 2

    # 5. Failed transaction rolls back cleanly with zero partial commits.
    rb_db = tmp_path / "canonical" / "rollback.sqlite3"

    def _boom(count: int) -> None:
        if count == 1:
            raise RuntimeError("Simulated mid-batch failure")

    with SQLiteCanonicalStore(rb_db) as store:
        with pytest.raises(RuntimeError, match="Simulated mid-batch failure"):
            store.ingest_batch(b1, after_insert_hook=_boom)
        assert store.fetch_canonical_candles() == ()
        assert store.fetch_quarantine_records() == ()
        assert store.fetch_ingestion_runs() == ()


@pytest.mark.unit
def test_deterministic_reproducibility_and_dry_run_no_db_mutation(tmp_path: Path) -> None:
    rows: list[object] = [["2026-12-07T09:15:00+05:30", 100.0, 101.0, 99.0, 100.5, 500]]
    mp, raw_path, raw_bytes = _write_phase1_fixture(tmp_path, rows)
    src = load_phase1_manifest(mp, data_dir=tmp_path)
    b_a = normalize_raw_artifact(src, raw_bytes, ingested_at_utc=FIXED_INGEST)
    b_b = normalize_raw_artifact(src, raw_bytes, ingested_at_utc=FIXED_INGEST)
    assert b_a.accepted_candles == b_b.accepted_candles
    assert b_a.schema_version == CANONICAL_SCHEMA_VERSION
    assert b_a.normalization_version == DEFAULT_NORMALIZATION_VERSION
    assert raw_path.read_bytes() == raw_bytes

    # Dry-run on missing DB does NOT create DB file.
    missing_db = tmp_path / "canonical" / "dry.sqlite3"
    with SQLiteCanonicalStore(missing_db) as store:
        s_dry = store.ingest_batch(b_a, dry_run=True)
    assert s_dry.dry_run is True
    assert s_dry.database_modified is False
    assert s_dry.accepted_inserted == 1
    assert not missing_db.exists()

    # Dry-run on existing DB leaves file bytes SHA256 identical.
    with SQLiteCanonicalStore(missing_db) as store:
        store.ingest_batch(b_a, dry_run=False)
    before_sha = hashlib.sha256(missing_db.read_bytes()).hexdigest()
    with SQLiteCanonicalStore(missing_db) as store:
        s_dry2 = store.ingest_batch(b_a, dry_run=True)
    after_sha = hashlib.sha256(missing_db.read_bytes()).hexdigest()
    assert s_dry2.duplicate_unchanged == 1
    assert s_dry2.accepted_inserted == 0
    assert s_dry2.database_modified is False
    assert before_sha == after_sha
