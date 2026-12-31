"""Unit tests for raw artifact persistence, SHA256 checksums, and manifests."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from fuzzy_journey.data.ingestion import build_manifest, compute_sha256, save_raw_bytes
from fuzzy_journey.data.providers import UpstoxProvider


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
    }
    assert set(data) == expected_keys
    assert data["corporate_action_adjustment_status"] == "unconfirmed"
    assert "token" not in str(data).lower()
    assert "authorization" not in str(data).lower()
