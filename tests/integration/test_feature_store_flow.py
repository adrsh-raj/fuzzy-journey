"""Integration tests connecting Phase 2 SQLiteCanonicalStore to Phase 3 FeatureEngine."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from fuzzy_journey.data.canonical import load_phase1_manifest, normalize_raw_artifact
from fuzzy_journey.data.storage import SQLiteCanonicalStore
from fuzzy_journey.features import (
    CORPORATE_ACTION_WARNING,
    FeatureInputError,
    compute_feature_batch,
)

IST = ZoneInfo("Asia/Kolkata")
ENDPOINT_TEMPLATE = (
    "/v3/historical-candle/{instrument_key}/minutes/{interval}/{to_date}/{from_date}"
)


def _write_manifest_sidecar(path: Path) -> None:
    manifest_bytes = path.read_bytes()
    path.with_suffix(path.suffix + ".sha256").write_text(
        hashlib.sha256(manifest_bytes).hexdigest() + "\n", encoding="ascii"
    )


@pytest.mark.integration
def test_feature_engine_consumes_sqlite_continuous_candles_only(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    raw_rel = Path("raw/upstox/historical/NSE_EQ_INE002A01018_5m_2026-07-01_2026-07-01.json")
    raw_path = data_dir / raw_rel
    raw_path.parent.mkdir(parents=True, exist_ok=True)

    # 25 continuous pre-CAS bars so EMA9, EMA20, RSI14, ATR14, vol_sma20, rvol20, RV20 all emit.
    start = datetime(2026, 7, 1, 9, 15, tzinfo=IST)
    rows: list[list[object]] = []
    for i in range(25):
        ts = (start + timedelta(minutes=5 * i)).isoformat()
        close = round(100.0 + i * 0.5 + (0.25 if i % 2 == 0 else -0.25), 2)
        rows.append([ts, close - 0.2, close + 0.8, close - 0.8, close, 100 + i * 5, 0])

    raw_bytes = json.dumps({"status": "success", "data": {"candles": rows}}).encode("utf-8")
    raw_path.write_bytes(raw_bytes)
    raw_sha = hashlib.sha256(raw_bytes).hexdigest()

    manifest_path = data_dir / "manifests" / "hist.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(
            {
                "provider": "upstox",
                "api_version": "v3",
                "endpoint_identifier": ENDPOINT_TEMPLATE,
                "instrument_key": "NSE_EQ|INE002A01018",
                "symbol": "RELIANCE",
                "interval": "5m",
                "from_date": "2026-07-01",
                "to_date": "2026-07-01",
                "retrieved_at_utc": "2026-12-31T15:00:00+00:00",
                "exchange_timezone": "Asia/Kolkata",
                "record_count": len(rows),
                "sha256": raw_sha,
                "schema_version": "1.0",
                "corporate_action_adjustment_status": "unconfirmed",
                "provenance": "Mocked Phase 3 integration fixture; private research only.",
                "raw_file_path": str(raw_rel),
                "cas_eligible_at_retrieval": False,
                "cas_eligible_status": "not_eligible",
                "cas_eligible_as_of_date": "2026-12-31",
            }
        ),
        encoding="utf-8",
    )
    _write_manifest_sidecar(manifest_path)

    source_ref = load_phase1_manifest(manifest_path, data_dir=data_dir)
    batch = normalize_raw_artifact(source_ref, raw_bytes)
    db_path = data_dir / "canonical" / "fuzzy_journey.sqlite3"
    store = SQLiteCanonicalStore(db_path)
    try:
        summary = store.ingest_batch(batch)
        assert summary.accepted_inserted == 25
        assert summary.quarantined == 0

        continuous = store.fetch_canonical_candles(
            instrument_key="NSE_EQ|INE002A01018",
            session_class="continuous",
            normalization_version="1.0",
        )
        assert len(continuous) == 25

        # Also prove closing_auction rows (when present) are rejected if passed to the engine.
        all_rows = store.fetch_canonical_candles(instrument_key="NSE_EQ|INE002A01018")
        assert all_rows == continuous

        result = compute_feature_batch(continuous)
        assert result.summary.input_count == 25
        assert result.summary.output_count == 25
        assert result.summary.intraday_gap_count == 0
        assert result.summary.corporate_action_adjustment_status == "unconfirmed"
        assert CORPORATE_ACTION_WARNING in result.summary.warnings

        last = result.records[-1]
        assert last.instrument_key == "NSE_EQ|INE002A01018"
        assert last.source_raw_sha256 == raw_sha
        assert last.available_at_utc == last.bar_end_utc
        assert last.ema_by_period[9] is not None
        assert last.ema_by_period[20] is not None
        assert last.ema_by_period[50] is None
        assert last.rsi is not None
        assert last.atr is not None
        assert last.session_vwap_proxy is not None
        assert last.volume_sma is not None
        assert last.relative_volume is not None
        assert last.realized_volatility is not None
        assert last.volatility_regime is None  # requires 60 prior valid RVs

        # Verify session filter protects against mixing auction records from storage.
        mixed_raw_rel = Path(
            "raw/upstox/historical/NSE_EQ_INE002A01018_5m_2026-12-07_2026-12-07.json"
        )
        mixed_raw_path = data_dir / mixed_raw_rel
        mixed_rows = [
            ["2026-12-07T15:25:00+05:30", 120.0, 121.0, 119.0, 120.5, 500, 0],
            ["2026-12-07T15:30:00+05:30", 120.5, 120.5, 120.5, 120.5, 100, 0],
        ]
        mixed_bytes = json.dumps({"status": "success", "data": {"candles": mixed_rows}}).encode(
            "utf-8"
        )
        mixed_raw_path.write_bytes(mixed_bytes)
        mixed_sha = hashlib.sha256(mixed_bytes).hexdigest()
        mixed_manifest = data_dir / "manifests" / "hist_cas.json"
        mixed_manifest.write_text(
            json.dumps(
                {
                    "provider": "upstox",
                    "api_version": "v3",
                    "endpoint_identifier": ENDPOINT_TEMPLATE,
                    "instrument_key": "NSE_EQ|INE002A01018",
                    "symbol": "RELIANCE",
                    "interval": "5m",
                    "from_date": "2026-12-07",
                    "to_date": "2026-12-07",
                    "retrieved_at_utc": "2026-12-07T15:45:00+00:00",
                    "exchange_timezone": "Asia/Kolkata",
                    "record_count": len(mixed_rows),
                    "sha256": mixed_sha,
                    "schema_version": "1.0",
                    "corporate_action_adjustment_status": "unconfirmed",
                    "provenance": "Mocked confirmed-CAS fixture; private research only.",
                    "raw_file_path": str(mixed_raw_rel),
                    "cas_eligible_at_retrieval": True,
                    "cas_eligible_status": "eligible",
                    "cas_eligible_as_of_date": "2026-12-07",
                }
            ),
            encoding="utf-8",
        )
        _write_manifest_sidecar(mixed_manifest)
        cas_ref = load_phase1_manifest(mixed_manifest, data_dir=data_dir)
        cas_batch = normalize_raw_artifact(cas_ref, mixed_bytes)
        cas_summary = store.ingest_batch(cas_batch)
        assert cas_summary.continuous_accepted == 1
        assert cas_summary.closing_auction_accepted == 1

        unfiltered = store.fetch_canonical_candles(instrument_key="NSE_EQ|INE002A01018")
        assert any(c.session_class == "closing_auction" for c in unfiltered)
        with pytest.raises(FeatureInputError, match="closing_auction"):
            compute_feature_batch(unfiltered)
    finally:
        store.close()
