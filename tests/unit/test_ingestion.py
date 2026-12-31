"""Unit tests for raw artifact persistence, SHA256 checksums, empty responses, and manifests."""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from fuzzy_journey.config import SecretValue
from fuzzy_journey.data.ingestion import (
    build_manifest,
    compute_sha256,
    fetch_and_persist_sample_history,
    save_raw_bytes,
)
from fuzzy_journey.data.models import InstrumentRecord
from fuzzy_journey.data.providers import UpstoxProvider
from fuzzy_journey.data.validation import SESSION_CLASSIFICATION_VERSION

IST = ZoneInfo("Asia/Kolkata")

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
)


@pytest.mark.unit
def test_save_raw_bytes_and_manifest_contain_required_fields_and_no_secrets(
    tmp_path: Path,
) -> None:
    raw = b'{"status":"success","data":{"candles":[]}}'
    target = tmp_path / "raw" / "upstox" / "historical" / "sample.json"
    checksum = save_raw_bytes(target, raw)

    assert target.read_bytes() == raw
    assert checksum == hashlib.sha256(raw).hexdigest()
    assert checksum == compute_sha256(raw)

    metadata = UpstoxProvider().get_provider_metadata()
    manifest = build_manifest(
        metadata=metadata,
        endpoint_identifier=metadata.historical_endpoint_template,
        retrieved_at_utc="2026-12-31T14:00:00+00:00",
        record_count=0,
        sha256=checksum,
        raw_file_path="raw/upstox/historical/sample.json",
        provenance="Unit test fixture",
        instrument_key="NSE_EQ|INE002A01018",
        symbol="RELIANCE",
        interval="5m",
        from_date="2026-12-01",
        to_date="2026-12-02",
    )

    data = manifest.to_dict()
    expected_keys = {
        "provider",
        "api_version",
        "endpoint_identifier",
        "instrument_key",
        "symbol",
        "interval",
        "from_date",
        "to_date",
        "retrieved_at_utc",
        "exchange_timezone",
        "record_count",
        "sha256",
        "schema_version",
        "corporate_action_adjustment_status",
        "provenance",
        "raw_file_path",
        "session_classification_version",
        "session_schedule_ids",
        "session_schedule_sources",
        "cas_eligible_at_retrieval",
        "cas_eligible_status",
        "cas_eligible_as_of_date",
        "historical_cas_eligibility_status",
        "source_commit_sha",
    }
    assert set(data) == expected_keys
    assert data["corporate_action_adjustment_status"] == "unconfirmed"
    assert "token" not in str(data).lower()
    assert "authorization" not in str(data).lower()


@pytest.mark.unit
def test_empty_historical_response_is_preserved_for_audit_but_fails_validation(
    tmp_path: Path,
) -> None:
    empty_body = b'{"status":"success","data":{"candles":[]}}'

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=empty_body)

    with UpstoxProvider(
        access_token=SecretValue("dummy-only-token"),
        transport=httpx.MockTransport(handler),
    ) as provider:
        result = fetch_and_persist_sample_history(
            provider,
            instrument_key=RELIANCE.instrument_key,
            symbol=RELIANCE.trading_symbol,
            interval="5m",
            from_date=date(2026, 12, 1),
            to_date=date(2026, 12, 2),
            output_dir=tmp_path,
            instruments=[RELIANCE],
        )

    assert result.raw_path.read_bytes() == empty_body
    assert result.manifest.record_count == 0
    assert result.manifest.sha256 == compute_sha256(empty_body)
    assert result.validation_report.is_valid is False
    assert result.validation_report.coverage_status == "NO_DATA"
    assert any(issue.code == "NO_DATA" for issue in result.validation_report.issues)


@pytest.mark.unit
def test_manifest_persists_session_schedule_metadata_and_keeps_raw_bytes_unchanged(
    tmp_path: Path,
) -> None:
    rows: list[list[object]] = []
    for day, end_t in ((date(2026, 12, 4), time(15, 25)), (date(2026, 12, 7), time(15, 35))):
        cur = datetime.combine(day, time(9, 15), tzinfo=IST)
        stop = datetime.combine(day, end_t, tzinfo=IST)
        while cur <= stop:
            vol = (
                0
                if (day == date(2026, 12, 4) and cur.time() in {time(15, 15), time(15, 20)})
                else 100
            )
            rows.append([cur.isoformat(), 100.0, 101.0, 99.0, 100.5, vol, 0])
            cur += timedelta(minutes=5)
    rows.reverse()  # Descending provider payload must stay verbatim on disk.
    raw_body = json.dumps({"status": "success", "data": {"candles": rows}}).encode("utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=raw_body)

    with UpstoxProvider(
        access_token=SecretValue("dummy-only-token"),
        transport=httpx.MockTransport(handler),
    ) as provider:
        result = fetch_and_persist_sample_history(
            provider,
            instrument_key=RELIANCE.instrument_key,
            symbol=RELIANCE.trading_symbol,
            interval="5m",
            from_date=date(2026, 12, 4),
            to_date=date(2026, 12, 7),
            output_dir=tmp_path,
            instruments=[RELIANCE],
            source_commit_sha="deadbeef" * 5,
        )

    assert result.raw_path.read_bytes() == raw_body
    manifest_json = json.loads(result.manifest_path.read_text(encoding="utf-8"))
    assert manifest_json["session_classification_version"] == SESSION_CLASSIFICATION_VERSION
    assert manifest_json["session_schedule_ids"] == [
        "nse_eq_unconfirmed_cas_2026_08_03_to_2026_12_06_v2",
        "nse_eq_unconfirmed_cas_from_2026_12_07_v2",
    ]
    assert len(manifest_json["session_schedule_sources"]) == 2
    assert manifest_json["cas_eligible_at_retrieval"] is True
    assert manifest_json["cas_eligible_status"] == "eligible"
    assert manifest_json["cas_eligible_as_of_date"] == "2026-12-31"
    assert manifest_json["historical_cas_eligibility_status"] == "NOT_ASSESSED"
    assert manifest_json["source_commit_sha"] == "deadbeef" * 5
    vr = result.validation_report
    assert vr.is_valid is False
    assert vr.received_order == "descending"
    assert vr.sorted_for_validation is True
    assert vr.continuous_session.total_records == 147  # 72 + 75 guaranteed continuous
    assert vr.closing_auction_session.total_records == 0  # not asserted when NOT_ASSESSED
    assert vr.unclassified_extended_session.total_records == 5  # 3 + 2 differing windows
    assert vr.unclassified_extended_session.coverage_status == "NOT_ASSESSED"
    assert len(vr.ambiguous_cas_window_timestamps) == 5
    assert vr.outside_session_timestamps == ()
    assert vr.coverage_status == "NOT_ASSESSED"
