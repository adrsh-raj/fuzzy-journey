"""Mocked end-to-end integration tests for Phase 1 Upstox ingestion (no live calls)."""

from __future__ import annotations

import gzip
import json
import subprocess
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from fuzzy_journey.config import SecretValue
from fuzzy_journey.data.ingestion import (
    fetch_and_persist_instruments,
    fetch_and_persist_sample_history,
)
from fuzzy_journey.data.instruments import resolve_instrument
from fuzzy_journey.data.providers import UpstoxProvider

REPO_ROOT = Path(__file__).resolve().parents[2]
IST = ZoneInfo("Asia/Kolkata")


def _build_mock_instruments_gz() -> bytes:
    payload = [
        {
            "segment": "NSE_EQ",
            "name": "RELIANCE INDUSTRIES LTD",
            "exchange": "NSE",
            "isin": "INE002A01018",
            "instrument_type": "EQ",
            "instrument_key": "NSE_EQ|INE002A01018",
            "lot_size": 1,
            "exchange_token": "2885",
            "tick_size": 5.0,
            "trading_symbol": "RELIANCE",
        }
    ]
    return gzip.compress(json.dumps(payload).encode("utf-8"))


def _build_descending_day_candles(trading_date: date) -> bytes:
    rows: list[list[object]] = []
    current = datetime.combine(trading_date, time(9, 15), tzinfo=IST)
    stop = datetime.combine(trading_date, time(15, 25), tzinfo=IST)
    while current <= stop:
        rows.append([current.isoformat(), 100.0, 101.0, 99.0, 100.5, 1000, 0])
        current += timedelta(minutes=5)
    # Upstox commonly returns candles newest-first (descending).
    rows.reverse()
    return json.dumps({"status": "success", "data": {"candles": rows}}).encode("utf-8")


@pytest.mark.integration
def test_mocked_upstox_end_to_end_pipeline(tmp_path: Path) -> None:
    instruments_gz = _build_mock_instruments_gz()
    candles_json = _build_descending_day_candles(date(2026, 12, 1))
    dummy_token = SecretValue("mock-only-access-token")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "assets.upstox.com":
            assert "Authorization" not in request.headers
            return httpx.Response(200, content=instruments_gz)
        if request.url.host == "api.upstox.com":
            assert request.headers["Authorization"] == f"Bearer {dummy_token.get_secret_value()}"
            return httpx.Response(200, content=candles_json)
        return httpx.Response(404)

    with UpstoxProvider(
        access_token=dummy_token,
        transport=httpx.MockTransport(handler),
    ) as provider:
        inst = fetch_and_persist_instruments(provider, output_dir=tmp_path)
        assert inst.http_status == 200
        assert inst.raw_path.read_bytes() == instruments_gz
        assert inst.manifest_path.is_file()

        reliance = resolve_instrument("RELIANCE", inst.instruments)
        sample = fetch_and_persist_sample_history(
            provider,
            instrument_key=reliance.instrument_key,
            symbol=reliance.trading_symbol,
            interval="5m",
            from_date=date(2026, 12, 1),
            to_date=date(2026, 12, 1),
            output_dir=tmp_path,
        )

    assert sample.http_status == 200
    assert sample.raw_path.read_bytes() == candles_json
    assert sample.manifest.record_count == 75
    assert sample.validation_report.received_order == "descending"
    assert sample.validation_report.sorted_for_validation is True
    assert sample.validation_report.is_valid is True
    assert sample.validation_report.expected_missing_intervals == ()
    assert dummy_token.get_secret_value() not in sample.manifest_path.read_text(encoding="utf-8")
    assert dummy_token.get_secret_value() not in sample.validation_report_path.read_text(
        encoding="utf-8"
    )


@pytest.mark.integration
def test_cli_stops_safely_when_access_token_missing(tmp_path: Path) -> None:
    env = {
        "PATH": "/usr/bin:/bin",
        "FUZZY_JOURNEY_ENV": "test",
        "FUZZY_JOURNEY_DATA_DIR": str(tmp_path),
    }
    result = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "fetch_sample_history.py"),
            "--symbol",
            "RELIANCE",
            "--interval",
            "5m",
            "--from-date",
            "2026-12-01",
            "--to-date",
            "2026-12-02",
            "--smoke-test",
            "--output-dir",
            str(tmp_path),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    payload = json.loads(result.stderr)
    assert payload["status"] == "NOT_VERIFIED"
    assert "UPSTOX_ACCESS_TOKEN" in payload["expected_env_vars"]
