"""Phase 3.5 adversarial regression tests for F5, F6, F8, F9, F12, and snapshots."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from fuzzy_journey.config import SecretValue
from fuzzy_journey.data.canonical import (
    MANIFEST_TRUST_TAMPER_EVIDENT,
    MANIFEST_TRUST_UNSIGNED_LEGACY,
    CanonicalCandle,
    ObservationRevisionRecord,
    RawArtifactVerificationError,
    compute_manifest_semantic_digest,
    load_phase1_manifest,
    normalize_raw_artifact,
    resolve_and_verify_raw_artifact,
)
from fuzzy_journey.data.canonical.snapshot import build_dataset_snapshot
from fuzzy_journey.data.ingestion import fetch_and_persist_sample_history
from fuzzy_journey.data.models import CandleRecord, HistoricalFetchResult, InstrumentRecord
from fuzzy_journey.data.providers import ProviderContractError, UpstoxProvider
from fuzzy_journey.data.storage import SQLiteCanonicalStore
from fuzzy_journey.data.validation.schedules import SessionSchedule
from fuzzy_journey.features import FeatureConfig, FeatureEngine, SessionContext
from fuzzy_journey.features.indicators import SameSlotRelativeVolumeIndicator

IST = ZoneInfo("Asia/Kolkata")
KEY_REL = "NSE_EQ|INE002A01018"
KEY_INFY = "NSE_EQ|INE009A01021"
ENDPOINT = "/v3/historical-candle/{instrument_key}/minutes/{interval}/{to_date}/{from_date}"


def _write_manifest(path: Path, payload: dict[str, object]) -> None:
    encoded = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    path.write_bytes(encoded)
    path.with_suffix(path.suffix + ".sha256").write_text(
        hashlib.sha256(encoded).hexdigest() + "\n", encoding="ascii"
    )


def _make_fixture(
    root: Path,
    rows: list[object],
    *,
    name: str = "a",
    symbol: str = "RELIANCE",
    instrument_key: str = KEY_REL,
    from_date: str = "2026-12-07",
    to_date: str = "2026-12-07",
    retrieved_at_utc: str = "2026-12-31T15:00:00+00:00",
    extra_top: dict[str, object] | None = None,
) -> tuple[Path, Path, bytes]:
    raw_rel = f"raw/upstox/historical/{name}.json"
    raw_path = root / raw_rel
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    body: dict[str, object] = {"status": "success", "data": {"candles": rows}}
    if extra_top:
        body.update(extra_top)
    raw_bytes = json.dumps(body).encode("utf-8")
    raw_path.write_bytes(raw_bytes)
    payload: dict[str, object] = {
        "provider": "upstox",
        "api_version": "v3",
        "endpoint_identifier": ENDPOINT,
        "instrument_key": instrument_key,
        "symbol": symbol,
        "interval": "5m",
        "from_date": from_date,
        "to_date": to_date,
        "retrieved_at_utc": retrieved_at_utc,
        "exchange_timezone": "Asia/Kolkata",
        "record_count": len(rows),
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "schema_version": "1.0",
        "corporate_action_adjustment_status": "unconfirmed",
        "provenance": "Synthetic Phase 3.5 test fixture.",
        "raw_file_path": raw_rel,
        "cas_eligible_at_retrieval": True,
        "cas_eligible_status": "eligible",
        "cas_eligible_as_of_date": "2026-12-07",
    }
    mp = root / "manifests" / f"{name}.json"
    mp.parent.mkdir(parents=True, exist_ok=True)
    _write_manifest(mp, payload)
    return mp, raw_path, raw_bytes


def _sample_instruments() -> tuple[InstrumentRecord, ...]:
    return (
        InstrumentRecord(
            trading_symbol="RELIANCE",
            name="RELIANCE INDUSTRIES LTD",
            isin="INE002A01018",
            instrument_key=KEY_REL,
            exchange="NSE",
            segment="NSE_EQ",
            instrument_type="EQ",
            tick_size=10.0,
            lot_size=1,
            exchange_token="2885",
            source="https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz",
            downloaded_at="2026-12-31T00:00:00+00:00",
            cas_eligible=True,
            cas_eligible_status="eligible",
        ),
        InstrumentRecord(
            trading_symbol="INFY",
            name="INFOSYS LIMITED",
            isin="INE009A01021",
            instrument_key=KEY_INFY,
            exchange="NSE",
            segment="NSE_EQ",
            instrument_type="EQ",
            tick_size=10.0,
            lot_size=1,
            exchange_token="1594",
            source="https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz",
            downloaded_at="2026-12-31T00:00:00+00:00",
            cas_eligible=True,
            cas_eligible_status="eligible",
        ),
    )


def _feature_config() -> FeatureConfig:
    return FeatureConfig(
        ema_periods=(2, 3, 4),
        ema_alignment_periods=(2, 3, 4),
        ema_spread_periods=(2, 3),
        rsi_period=2,
        atr_period=2,
        volume_sma_period=2,
        relative_volume_period=2,
        return_horizons=(1, 2),
        realized_volatility_window=2,
        volatility_regime_lookback=2,
        same_slot_volume_lookback=5,
        same_slot_volume_min_sessions=3,
    )


def _make_canonical_candle(
    ist_start: datetime,
    *,
    open_p: float = 100.0,
    high_p: float = 101.0,
    low_p: float = 99.0,
    close_p: float = 100.0,
    volume: int = 100,
    schedule_id: str = "nse_eq_pre_cas_v2",
    schedule_version: str = "2.0",
    hist_cas_status: str = "NOT_APPLICABLE",
    cas_status: str = "missing",
) -> CanonicalCandle:
    utc_start = ist_start.astimezone(UTC)
    utc_end = utc_start + timedelta(minutes=5)
    return CanonicalCandle(
        exchange="NSE",
        segment="NSE_EQ",
        instrument_key=KEY_REL,
        trading_symbol="RELIANCE",
        interval="5m",
        bar_start_utc=utc_start.isoformat(),
        bar_end_utc=utc_end.isoformat(),
        exchange_local_date=ist_start.date().isoformat(),
        exchange_local_time=ist_start.time().isoformat(),
        original_source_timestamp=ist_start.isoformat(),
        open=open_p,
        high=high_p,
        low=low_p,
        close=close_p,
        volume=volume,
        open_interest=None,
        session_class="continuous",
        session_classification_version=schedule_version,
        session_schedule_id=schedule_id,
        cas_eligible_status=cas_status,
        historical_cas_eligibility_status=hist_cas_status,
        provider="upstox",
        source_raw_sha256="a" * 64,
        source_record_index=0,
        ingested_at_utc="2027-01-01T00:00:00+00:00",
        corporate_action_adjustment_status="unconfirmed",
        normalization_version="1.0",
        schema_version="1.0",
        quality_flags=(),
    )


@pytest.mark.unit
def test_f5_offset_equiv_duplicates_revisions_and_permutation_determinism(tmp_path: Path) -> None:
    row_ist = ["2026-12-07T09:15:00+05:30", 100.0, 101.0, 99.0, 100.5, 500]
    row_utc = ["2026-12-07T03:45:00Z", 100.0, 101.0, 99.0, 100.5, 500]
    row_rev = ["2026-12-07T09:15:00+05:30", 100.0, 102.0, 99.0, 101.5, 650]

    mp_a, _, raw_a = _make_fixture(tmp_path, [row_ist], name="art_a")
    mp_b, _, raw_b = _make_fixture(
        tmp_path, [row_utc], name="art_b", extra_top={"tag": "second-delivery"}
    )
    mp_c, _, raw_c = _make_fixture(tmp_path, [row_rev], name="art_c")

    ba = normalize_raw_artifact(
        load_phase1_manifest(mp_a, data_dir=tmp_path),
        raw_a,
        ingested_at_utc="2027-01-01T00:00:00+00:00",
    )
    bb = normalize_raw_artifact(
        load_phase1_manifest(mp_b, data_dir=tmp_path),
        raw_b,
        ingested_at_utc="2027-01-01T01:00:00+00:00",
    )
    bc = normalize_raw_artifact(
        load_phase1_manifest(mp_c, data_dir=tmp_path),
        raw_c,
        ingested_at_utc="2027-01-01T02:00:00+00:00",
    )

    db_ab = tmp_path / "canonical" / "ab.sqlite3"
    db_ba = tmp_path / "canonical" / "ba.sqlite3"
    with SQLiteCanonicalStore(db_ab) as store:
        assert store.ingest_batch(ba).accepted_inserted == 1
        s2 = store.ingest_batch(bb)
        assert s2.accepted_inserted == 0
        assert s2.duplicate_unchanged == 1
        assert s2.source_conflicts == 0
        obs = store.fetch_canonical_observations(instrument_key=KEY_REL)
        assert len(obs) == 2
        assert {o.delivery_classification for o in obs} == {
            "initial_delivery",
            "identical_delivery",
        }
        s3 = store.ingest_batch(bc)
        assert s3.source_conflicts == 1
        assert store.fetch_canonical_candles()[0].close == 100.5
        revs = store.fetch_observation_revisions(instrument_key=KEY_REL)
        assert len(revs) == 1
        assert revs[0].classification == "changed_delivery"
        assert revs[0].prior_source_raw_sha256 == ba.source.raw_sha256
        assert revs[0].incoming_source_raw_sha256 == bc.source.raw_sha256
        assert set(revs[0].changed_fields) == {"close", "high", "volume"}

    # Append-only trigger rejects updates/deletes on observation_revisions.
    with sqlite3.connect(db_ab) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE observation_revisions SET classification = 'x'")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM observation_revisions")

    # Input-order permutation yields identical canonical & observation digests.
    # For non-conflicting overlapping deliveries ([ba, bb] vs [bb, ba]), snapshot IDs match.
    with SQLiteCanonicalStore(db_ba) as store_perm:
        store_perm.ingest_batch(bb)
        store_perm.ingest_batch(ba)
        store_perm.ingest_batch(bc)

    with SQLiteCanonicalStore(db_ab) as s_ab, SQLiteCanonicalStore(db_ba) as s_ba:
        snap_ab = build_dataset_snapshot(
            provider="upstox",
            endpoint_identifier=ENDPOINT,
            interval="5m",
            requested_from_date="2026-12-07",
            requested_to_date="2026-12-07",
            cohort=[
                {"instrument_key": KEY_REL, "isin": "INE002A01018", "trading_symbol": "RELIANCE"}
            ],
            raw_artifact_sha256s=[ba.source.raw_sha256, bb.source.raw_sha256],
            manifest_semantic_sha256s=[
                ba.source.manifest_semantic_sha256,
                bb.source.manifest_semantic_sha256,
            ],
            candles=s_ab.fetch_canonical_candles(),
            observations=s_ab.fetch_canonical_observations(),
        )
        snap_ba = build_dataset_snapshot(
            provider="upstox",
            endpoint_identifier=ENDPOINT,
            interval="5m",
            requested_from_date="2026-12-07",
            requested_to_date="2026-12-07",
            cohort=[
                {"instrument_key": KEY_REL, "isin": "INE002A01018", "trading_symbol": "RELIANCE"}
            ],
            raw_artifact_sha256s=[bb.source.raw_sha256, ba.source.raw_sha256],
            manifest_semantic_sha256s=[
                bb.source.manifest_semantic_sha256,
                ba.source.manifest_semantic_sha256,
            ],
            candles=s_ba.fetch_canonical_candles(),
            observations=s_ba.fetch_canonical_observations(),
        )
        assert snap_ab.snapshot_id == snap_ba.snapshot_id
        assert snap_ab.snapshot_digest == snap_ba.snapshot_digest
        assert snap_ab.payload["final_gate_status"] == "BLOCKED"
        # Revision linkage records whichever artifact was persisted first as prior baseline.
        assert s_ba.fetch_observation_revisions()[0].prior_source_raw_sha256 == bb.source.raw_sha256


@pytest.mark.unit
def test_f6_microsecond_watermark_and_naive_rejection_all_paths(tmp_path: Path) -> None:
    row_done = ["2026-12-07T09:15:00+05:30", 100.0, 101.0, 99.0, 100.5, 100]  # ends 03:50:00+00:00
    row_forming = ["2026-12-07T09:20:00+05:30", 100.5, 101.5, 100.0, 101.0, 200]

    # Exact equality accepted; -1us before end quarantined; +1us after end accepted.
    for label, wm, expect_accepted in [
        ("minus_1us", "2026-12-07T03:49:59.999999+00:00", 0),
        ("equal_ist", "2026-12-07T09:20:00+05:30", 1),
        ("plus_1us", "2026-12-07T03:50:00.000001Z", 1),
    ]:
        mp, _, raw = _make_fixture(tmp_path, [row_done], name=label, retrieved_at_utc=wm)
        src = load_phase1_manifest(mp, data_dir=tmp_path)
        batch = normalize_raw_artifact(src, raw, ingested_at_utc="2027-01-01T00:00:00+00:00")
        assert len(batch.accepted_candles) == expect_accepted
        if expect_accepted == 0:
            assert batch.quarantine_records[0].reason_codes == (
                "FORMING_OR_FUTURE_BAR_PAST_WATERMARK",
            )

    # Mixed batch keeps completed bar and quarantines only forming bar.
    mp_mix, _, raw_mix = _make_fixture(
        tmp_path,
        [row_done, row_forming],
        name="mixed",
        retrieved_at_utc="2026-12-07T03:50:00+00:00",
    )
    src_mix = load_phase1_manifest(mp_mix, data_dir=tmp_path)
    mix = normalize_raw_artifact(src_mix, raw_mix, ingested_at_utc="2027-01-01T00:00:00+00:00")
    assert len(mix.accepted_candles) == 1
    assert len(mix.quarantine_records) == 1
    assert mix.quarantine_records[0].reason_codes == ("FORMING_OR_FUTURE_BAR_PAST_WATERMARK",)

    # Direct SourceManifestRef bypass with naive/malformed retrieved_at_utc fails closed.
    for bad_wm in ("2026-12-07T03:50:00", "", "not-a-timestamp"):
        naive_src = replace(src_mix, retrieved_at_utc=bad_wm)
        with pytest.raises(RawArtifactVerificationError, match="retrieved_at_utc"):
            normalize_raw_artifact(naive_src, raw_mix, ingested_at_utc="2027-01-01T00:00:00+00:00")

    # UpstoxProvider rejects naive injected clock.
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "success", "data": {"candles": []}})

    with (
        UpstoxProvider(
            access_token=SecretValue("unit-test-token-not-real"),
            transport=httpx.MockTransport(_handler),
            now_fn=lambda: datetime(2026, 12, 7, 9, 20),  # naive!
        ) as provider,
        pytest.raises(ProviderContractError, match="naive datetime"),
    ):
        provider.get_historical_candles(
            instrument_key=KEY_REL,
            interval="5m",
            from_date=date(2026, 12, 7),
            to_date=date(2026, 12, 7),
            instruments=_sample_instruments(),
        )

    # Pipeline rejects naive retrieved_at_utc from any provider implementation.
    class _NaiveProvider:
        def get_provider_metadata(self) -> object:
            raise AssertionError("Should fail before metadata persistence")

        def get_instruments(self) -> object:
            raise AssertionError("Unused")

        def get_historical_candles(self, **kwargs: object) -> HistoricalFetchResult:
            return HistoricalFetchResult(
                candles=(
                    CandleRecord(
                        timestamp=datetime(2026, 12, 7, 9, 15, tzinfo=IST),
                        open=100.0,
                        high=101.0,
                        low=99.0,
                        close=100.5,
                        volume=10,
                    ),
                ),
                raw_body=b"{}",
                http_status=200,
                retrieved_at_utc="2026-12-07T09:20:00",  # naive!
                endpoint_identifier=ENDPOINT,
                instrument_key=KEY_REL,
                interval="5m",
                from_date="2026-12-07",
                to_date="2026-12-07",
                raw_timestamps=("2026-12-07T09:15:00+05:30",),
            )

    with pytest.raises(ValueError, match="timezone offset"):
        fetch_and_persist_sample_history(
            _NaiveProvider(),  # type: ignore[arg-type]
            instrument_key=KEY_REL,
            symbol="RELIANCE",
            interval="5m",
            from_date=date(2026, 12, 7),
            to_date=date(2026, 12, 7),
            output_dir=tmp_path / "pipe",
        )


@pytest.mark.unit
def test_f12_manifest_semantic_digest_bod_crosscheck_and_trust_model(tmp_path: Path) -> None:
    row = ["2026-12-07T09:15:00+05:30", 100.0, 101.0, 99.0, 100.5, 500]
    mp, raw_path, _ = _make_fixture(tmp_path, [row], name="f12")
    instruments = _sample_instruments()

    src = load_phase1_manifest(mp, data_dir=tmp_path, instruments=instruments)
    assert src.integrity_status == MANIFEST_TRUST_TAMPER_EVIDENT
    assert src.isin == "INE002A01018"
    assert len(src.manifest_semantic_sha256) == 64

    # Self-hash field excluded from compute_manifest_semantic_digest.
    base_payload = json.loads(mp.read_text(encoding="utf-8"))
    d1 = compute_manifest_semantic_digest(base_payload)
    d2 = compute_manifest_semantic_digest({**base_payload, "manifest_semantic_sha256": "f" * 64})
    assert d1 == d2

    # Dual tamper (manifest AND sidecar recomputed) changing RELIANCE -> INFY is caught by BOD!
    tampered = dict(base_payload)
    tampered["symbol"] = "INFY"
    _write_manifest(mp, tampered)
    with pytest.raises(RawArtifactVerificationError, match="symbol 'INFY' does not match master"):
        load_phase1_manifest(mp, data_dir=tmp_path, instruments=instruments)

    # Without BOD cross-check or external signature, dual tamper stays TAMPER_EVIDENT_ONLY.
    dual_tampered = load_phase1_manifest(mp, data_dir=tmp_path)
    assert dual_tampered.integrity_status == MANIFEST_TRUST_TAMPER_EVIDENT
    assert dual_tampered.manifest_semantic_sha256 != src.manifest_semantic_sha256

    # Rejects from_date > to_date, invalid schema_version, unknown price basis, wrong provider.
    for field_name, bad_val, pattern in [
        ("isin", "INE009A01021", "isin"),
        ("provider", "other", "provider"),
        ("schema_version", "9.9", "schema_version"),
        ("corporate_action_adjustment_status", "magic_adj", "corporate_action_adjustment_status"),
        ("from_date", "2026-12-09", "exceeds 'to_date'"),
    ]:
        bad = dict(base_payload)
        bad[field_name] = bad_val
        _write_manifest(mp, bad)
        with pytest.raises(RawArtifactVerificationError, match=pattern):
            load_phase1_manifest(mp, data_dir=tmp_path)

    # Wrong expected BOD digest fails closed.
    _write_manifest(mp, base_payload)
    bod_file = tmp_path / "bod.json"
    bod_file.write_text("[]", encoding="utf-8")
    with pytest.raises(RawArtifactVerificationError, match="BOD instrument master SHA256"):
        load_phase1_manifest(
            mp,
            data_dir=tmp_path,
            bod_master_raw_path=bod_file,
            expected_bod_master_sha256="0" * 64,
        )

    # Unsigned legacy opt-in explicitly reports UNSIGNED_LEGACY.
    mp.with_suffix(mp.suffix + ".sha256").unlink()
    legacy = load_phase1_manifest(mp, data_dir=tmp_path, allow_unsigned_manifest=True)
    assert legacy.integrity_status == MANIFEST_TRUST_UNSIGNED_LEGACY

    # Raw byte tamper fails SHA verification independently of manifest.
    raw_path.write_bytes(raw_path.read_bytes() + b" ")
    with pytest.raises(RawArtifactVerificationError, match="SHA256 mismatch"):
        resolve_and_verify_raw_artifact(legacy, data_dir=tmp_path)


@pytest.mark.unit
def test_f8_missing_opening_bar_does_not_bridge_overnight_gap() -> None:
    engine = FeatureEngine(config=_feature_config())
    d1 = datetime(2026, 7, 1, 9, 15, tzinfo=IST)
    d2_missing_open = datetime(2026, 7, 2, 9, 20, tzinfo=IST)  # 09:15 bar missing!
    engine.step(_make_canonical_candle(d1, close_p=100.0))
    rec = engine.step(
        _make_canonical_candle(
            d2_missing_open, open_p=110.0, high_p=111.0, low_p=109.0, close_p=110.0
        )
    )
    assert rec.vwap_session_opening_gap is True
    assert rec.overnight_gap_return is None
    assert rec.intraday_bar_log_return is None


@pytest.mark.unit
def test_f9_same_slot_isolates_special_sessions_and_reports_diagnostics() -> None:
    ind = SameSlotRelativeVolumeIndicator(lookback_sessions=5, min_sessions=3)
    for d in range(1, 4):
        base, rel, count, slot, diag = ind.update_with_diagnostics(
            f"2026-07-0{d}", "09:15:00", 0, slot_identity="continuous:regular:09:15"
        )
        assert base is None and rel is None and diag == "INSUFFICIENT_HISTORY"
        assert count == d - 1
        assert slot == "continuous:regular:09:15"
    base0, rel0, count0, _, diag0 = ind.update_with_diagnostics(
        "2026-07-04", "09:15:00", 100, slot_identity="continuous:regular:09:15"
    )
    assert base0 == 0.0 and rel0 is None and count0 == 3 and diag0 == "ZERO_MEDIAN_BASELINE"

    # Special override schedule slot must NOT mix with regular continuous slot at same HH:MM.
    special_sched = SessionSchedule(
        schedule_id="nse_cm_special_test_v1",
        version="1.0",
        effective_from=date(2026, 7, 1),
        effective_to=date(2026, 7, 10),
        source="synthetic_unit_test",
        cas_applicability="special_override",
        continuous_start=time(9, 15),
        continuous_end=time(15, 25),
    )
    ctx = SessionContext(
        special_schedules={date(2026, 7, 7): special_sched},
    )
    engine = FeatureEngine(config=_feature_config(), session_context=ctx)
    for d in (1, 2, 3):  # Wed Jul 1, Thu Jul 2, Fri Jul 3
        engine.step(_make_canonical_candle(datetime(2026, 7, d, 9, 15, tzinfo=IST), volume=1000))
        engine.step(_make_canonical_candle(datetime(2026, 7, d, 12, 0, tzinfo=IST), volume=100))
    # Mon Jul 6 regular 09:15 compares against prior 09:15 bars (median 1000), NOT 12:00 bars (100)!
    rec_reg = engine.step(
        _make_canonical_candle(datetime(2026, 7, 6, 9, 15, tzinfo=IST), volume=1500)
    )
    assert rec_reg.same_slot_identity == "continuous:regular:09:15"
    assert rec_reg.same_slot_sample_count == 3
    assert rec_reg.volume_same_slot_median == pytest.approx(1000.0)
    assert rec_reg.relative_volume_same_slot == pytest.approx(1.5)
    assert rec_reg.same_slot_diagnostic == "OK"

    # Tue Jul 7 special_override 09:15 has separate slot key and 0 prior special sessions!
    rec_spec = engine.step(
        _make_canonical_candle(
            datetime(2026, 7, 7, 9, 15, tzinfo=IST),
            volume=500,
            schedule_id="nse_cm_special_test_v1",
            schedule_version="1.0",
        )
    )
    assert rec_spec.same_slot_identity == "continuous:special_override:09:15"
    assert rec_spec.same_slot_sample_count == 0
    assert rec_spec.relative_volume_same_slot is None
    assert rec_spec.same_slot_diagnostic == "INSUFFICIENT_HISTORY"


@pytest.mark.unit
def test_upstox_provider_handles_http_gzip_content_encoding_without_double_decode() -> None:
    import gzip

    body = json.dumps(
        {
            "status": "success",
            "data": {"candles": [["2026-12-07T09:15:00+05:30", 100.0, 101.0, 99.0, 100.5, 500, 0]]},
        }
    ).encode("utf-8")
    compressed = gzip.compress(body)

    def _gzip_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={
                "Content-Type": "application/json",
                "Content-Encoding": "gzip",
                "Content-Length": str(len(compressed)),
            },
            content=compressed,
        )

    with UpstoxProvider(
        access_token=SecretValue("unit-test-token-not-real"),
        transport=httpx.MockTransport(_gzip_handler),
        now_fn=lambda: datetime(2026, 12, 7, 10, 0, tzinfo=UTC),
    ) as provider:
        result = provider.get_historical_candles(
            instrument_key=KEY_REL,
            interval="5m",
            from_date=date(2026, 12, 7),
            to_date=date(2026, 12, 7),
            instruments=_sample_instruments(),
        )
    assert len(result.candles) == 1
    assert result.raw_body == body


@pytest.mark.unit
def test_vendor_inconsistent_ohlc_preserved_for_raw_archive_and_quarantined_in_phase2(
    tmp_path: Path,
) -> None:
    from fuzzy_journey.data.providers.upstox import parse_historical_response

    bad_row = ["2024-06-25T09:15:00+05:30", 835.6, 843.8, 837.4, 843.8, 1801440]
    good_row = ["2024-06-25T09:20:00+05:30", 843.8, 845.0, 842.0, 844.5, 500000]
    raw = json.dumps({"status": "success", "data": {"candles": [bad_row, good_row]}}).encode(
        "utf-8"
    )
    candles, _ = parse_historical_response(raw)
    assert len(candles) == 2

    mp, _, raw_bytes = _make_fixture(
        tmp_path,
        [bad_row, good_row],
        name="hdfc_ohlc",
        symbol="HDFCBANK",
        instrument_key="NSE_EQ|INE040A01034",
        from_date="2024-06-25",
        to_date="2024-06-25",
    )
    batch = normalize_raw_artifact(
        load_phase1_manifest(mp, data_dir=tmp_path),
        raw_bytes,
        ingested_at_utc="2027-01-02T00:00:00+00:00",
    )
    assert len(batch.accepted_candles) == 1
    assert len(batch.quarantine_records) == 1
    assert "LOW_ABOVE_OPEN_CLOSE" in batch.quarantine_records[0].reason_codes


@pytest.mark.unit
def test_snapshot_preserves_unassessed_date_ranges_as_strings() -> None:
    from fuzzy_journey.data.validation.completeness import evaluate_completeness

    rep = evaluate_completeness(
        instrument_key=KEY_REL,
        interval="5m",
        from_date=date(2026, 12, 1),
        to_date=date(2026, 12, 7),
        candles=(),
        calendar_snapshot=None,
        trading_symbol="RELIANCE",
        isin="INE002A01018",
    )
    assert rep.unassessed_date_ranges == ("2026-12-01..2026-12-07",)
    snap = build_dataset_snapshot(
        provider="upstox",
        endpoint_identifier=ENDPOINT,
        interval="5m",
        requested_from_date="2026-12-01",
        requested_to_date="2026-12-07",
        cohort=[{"instrument_key": KEY_REL, "isin": "INE002A01018", "trading_symbol": "RELIANCE"}],
        raw_artifact_sha256s=(),
        manifest_semantic_sha256s=(),
        candles=(),
        completeness_reports=[rep],
    )
    summaries = snap.payload["per_instrument_completeness"]
    assert isinstance(summaries, list)
    assert summaries[0]["unassessed_date_ranges"] == ["2026-12-01..2026-12-07"]
    assert snap.payload["final_gate_status"] == "BLOCKED"


@pytest.mark.unit
def test_current_bod_cas_status_is_not_market_replay_identity(tmp_path: Path) -> None:
    row = ["2026-12-07T09:15:00+05:30", 100.0, 101.0, 99.0, 100.5, 500]
    mp_a, _, raw_a = _make_fixture(tmp_path, [row], name="bod_eligible")
    mp_b, _, raw_b = _make_fixture(
        tmp_path, [row], name="bod_missing", extra_top={"tag": "second-delivery"}
    )

    payload_b = json.loads(mp_b.read_text(encoding="utf-8"))
    # Keep the historical CAS boolean and effective date identical. Only the
    # current-BOD status label changes between these two source deliveries.
    payload_b["cas_eligible_status"] = "missing"
    _write_manifest(mp_b, payload_b)

    batch_a = normalize_raw_artifact(
        load_phase1_manifest(mp_a, data_dir=tmp_path),
        raw_a,
        ingested_at_utc="2027-01-01T00:00:00+00:00",
    )
    batch_b = normalize_raw_artifact(
        load_phase1_manifest(mp_b, data_dir=tmp_path),
        raw_b,
        ingested_at_utc="2027-01-01T01:00:00+00:00",
    )

    # Current BOD CAS eligibility is retrieval-time metadata. It must not turn
    # identical OHLCV observations into a false market-data revision.
    assert batch_a.accepted_candles[0].cas_eligible_status != (
        batch_b.accepted_candles[0].cas_eligible_status
    )
    assert (
        batch_a.accepted_candles[0].replay_equivalence_map()
        == batch_b.accepted_candles[0].replay_equivalence_map()
    )

    with SQLiteCanonicalStore(tmp_path / "canonical" / "bod-metadata.sqlite3") as store:
        first = store.ingest_batch(batch_a)
        second = store.ingest_batch(batch_b)
        assert first.accepted_inserted == 1
        assert second.accepted_inserted == 0
        assert second.duplicate_unchanged == 1
        assert second.source_conflicts == 0
        assert len(store.fetch_canonical_candles()) == 1
        assert len(store.fetch_canonical_observations()) == 2
        assert store.fetch_observation_revisions() == ()


@pytest.mark.unit
def test_snapshot_distinguishes_bod_metadata_revisions_from_market_revisions() -> None:
    base = ObservationRevisionRecord(
        revision_id=1,
        canonical_candle_id=1,
        prior_source_raw_sha256="a" * 64,
        prior_source_record_index=0,
        incoming_source_raw_sha256="b" * 64,
        incoming_source_record_index=0,
        provider="upstox",
        instrument_key=KEY_REL,
        interval="5m",
        bar_start_utc="2026-12-07T03:45:00+00:00",
        normalization_version="1.0",
        classification="changed_delivery",
        changed_fields=("cas_eligible_status",),
        raw_payload_json="{}",
        raw_file_path="raw/upstox/historical/new.json",
        manifest_file_path="manifests/new.json",
        from_date="2026-12-07",
        to_date="2026-12-07",
        retrieved_at_utc="2027-01-02T00:00:00+00:00",
        ingested_at_utc="2027-01-02T00:01:00+00:00",
    )

    metadata_snapshot = build_dataset_snapshot(
        provider="upstox",
        endpoint_identifier=ENDPOINT,
        interval="5m",
        requested_from_date="2022-01-01",
        requested_to_date="2027-01-01",
        cohort=(),
        raw_artifact_sha256s=(),
        manifest_semantic_sha256s=(),
        candles=(),
        revisions=(base,),
    )
    assert metadata_snapshot.payload["observation_revisions_count"] == 1
    assert metadata_snapshot.payload["observation_metadata_revisions_count"] == 1
    assert metadata_snapshot.payload["observation_material_revisions_count"] == 0
    metadata_reasons = metadata_snapshot.payload["snapshot_blocking_reasons"]
    assert isinstance(metadata_reasons, list)
    assert not any(
        isinstance(reason, str) and reason.startswith("OBSERVATION_REVISIONS_REQUIRE_REVIEW")
        for reason in metadata_reasons
    )

    market_snapshot = build_dataset_snapshot(
        provider="upstox",
        endpoint_identifier=ENDPOINT,
        interval="5m",
        requested_from_date="2022-01-01",
        requested_to_date="2027-01-01",
        cohort=(),
        raw_artifact_sha256s=(),
        manifest_semantic_sha256s=(),
        candles=(),
        revisions=(replace(base, changed_fields=("close",)),),
    )
    assert market_snapshot.payload["observation_revisions_count"] == 1
    assert market_snapshot.payload["observation_metadata_revisions_count"] == 0
    assert market_snapshot.payload["observation_material_revisions_count"] == 1
    market_reasons = market_snapshot.payload["snapshot_blocking_reasons"]
    assert isinstance(market_reasons, list)
    assert "OBSERVATION_REVISIONS_REQUIRE_REVIEW(1)" in market_reasons


@pytest.mark.unit
def test_snapshot_canonical_content_is_independent_of_current_bod_cas_status() -> None:
    candle = _make_canonical_candle(
        datetime(2026, 12, 7, 9, 15, tzinfo=IST),
        cas_status="eligible",
    )
    delivery_variant = replace(candle, cas_eligible_status="missing")
    eligible_snapshot = build_dataset_snapshot(
        provider="upstox",
        endpoint_identifier=ENDPOINT,
        interval="5m",
        requested_from_date="2026-12-07",
        requested_to_date="2026-12-07",
        cohort=[{"instrument_key": KEY_REL, "isin": "INE002A01018", "trading_symbol": "RELIANCE"}],
        raw_artifact_sha256s=("a" * 64,),
        manifest_semantic_sha256s=("b" * 64,),
        candles=(candle,),
    )
    missing_snapshot = build_dataset_snapshot(
        provider="upstox",
        endpoint_identifier=ENDPOINT,
        interval="5m",
        requested_from_date="2026-12-07",
        requested_to_date="2026-12-07",
        cohort=[{"instrument_key": KEY_REL, "isin": "INE002A01018", "trading_symbol": "RELIANCE"}],
        raw_artifact_sha256s=("a" * 64,),
        manifest_semantic_sha256s=("b" * 64,),
        candles=(delivery_variant,),
    )
    assert (
        eligible_snapshot.payload["canonical_content_sha256"]
        == missing_snapshot.payload["canonical_content_sha256"]
    )
    assert eligible_snapshot.snapshot_id == missing_snapshot.snapshot_id
