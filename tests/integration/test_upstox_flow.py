"""Mocked end-to-end integration tests for Phase 1 Upstox ingestion and CLI (no live calls)."""

from __future__ import annotations

import gzip
import importlib.util
import json
import subprocess
import sys
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import ModuleType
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
from fuzzy_journey.data.validation import ExchangeCalendar

REPO_ROOT = Path(__file__).resolve().parents[2]
CLI_SCRIPT = REPO_ROOT / "scripts" / "fetch_sample_history.py"
IST = ZoneInfo("Asia/Kolkata")


def _load_cli_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("fetch_sample_history", CLI_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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
            "tick_size": 10.0,
            "trading_symbol": "RELIANCE",
            "cas_eligible": False,
        },
        {
            "segment": "NSE_EQ",
            "name": "INFOSYS LIMITED",
            "exchange": "NSE",
            "isin": "INE009A01021",
            "instrument_type": "EQ",
            "instrument_key": "NSE_EQ|INE009A01021",
            "lot_size": 1,
            "exchange_token": "1594",
            "tick_size": 10.0,
            "trading_symbol": "INFY",
            "cas_eligible": True,
        },
    ]
    return gzip.compress(json.dumps(payload).encode("utf-8"))


def _build_descending_day_candles(trading_date: date) -> bytes:
    rows: list[list[object]] = []
    current = datetime.combine(trading_date, time(9, 15), tzinfo=IST)
    stop = datetime.combine(trading_date, time(15, 25), tzinfo=IST)
    while current <= stop:
        rows.append([current.isoformat(), 100.0, 101.0, 99.0, 100.5, 1000, 0])
        current += timedelta(minutes=5)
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
        reliance = resolve_instrument("RELIANCE", inst.instruments)
        sample = fetch_and_persist_sample_history(
            provider,
            instrument_key=reliance.instrument_key,
            symbol=reliance.trading_symbol,
            interval="5m",
            from_date=date(2026, 12, 1),
            to_date=date(2026, 12, 1),
            output_dir=tmp_path,
            calendar=ExchangeCalendar(calendar_complete=True),
            instruments=inst.instruments,
            historical_cas_eligibility_confirmed=True,
        )

    assert sample.http_status == 200
    assert sample.raw_path.read_bytes() == candles_json
    assert sample.manifest.record_count == 75
    assert sample.validation_report.received_order == "descending"
    assert sample.validation_report.sorted_for_validation is True
    assert sample.validation_report.coverage_status == "COMPLETE"
    assert sample.validation_report.continuous_session.total_records == 75
    assert sample.validation_report.closing_auction_session.total_records == 0
    assert sample.validation_report.is_valid is True
    assert dummy_token.get_secret_value() not in sample.manifest_path.read_text(encoding="utf-8")
    assert dummy_token.get_secret_value() not in sample.validation_report_path.read_text(
        encoding="utf-8"
    )


@pytest.mark.integration
def test_cli_autoloads_dotenv_respects_data_dir_and_handles_empty_response(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = _load_cli_module()
    configured_dir = tmp_path / "custom-data-root"
    override_dir = tmp_path / "cli-override-root"
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "\n".join(
            [
                "FUZZY_JOURNEY_ENV=research",
                f"FUZZY_JOURNEY_DATA_DIR={configured_dir}",
                "UPSTOX_ANALYTICS_TOKEN=dummy-dotenv-analytics-token",
            ]
        ),
        encoding="utf-8",
    )
    instruments_gz = _build_mock_instruments_gz()
    valid_candles = _build_descending_day_candles(date(2026, 12, 1))
    empty_candles = b'{"status":"success","data":{"candles":[]}}'

    def _make_mock_provider_class(candles_payload: bytes) -> type[UpstoxProvider]:
        class _MockUpstoxProvider(UpstoxProvider):
            def __init__(
                self,
                *,
                access_token: SecretValue | None = None,
                base_url: str = "https://api.upstox.com",
                instruments_url: str = (
                    "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"
                ),
                **kwargs: object,
            ) -> None:
                def handler(request: httpx.Request) -> httpx.Response:
                    if request.url.host == "assets.upstox.com":
                        return httpx.Response(200, content=instruments_gz)
                    return httpx.Response(200, content=candles_payload)

                super().__init__(
                    access_token=access_token,
                    base_url=base_url,
                    instruments_url=instruments_url,
                    transport=httpx.MockTransport(handler),
                )

        return _MockUpstoxProvider

    monkeypatch.chdir(tmp_path)
    for var in (
        "FUZZY_JOURNEY_ENV",
        "FUZZY_JOURNEY_DATA_DIR",
        "FUZZY_JOURNEY_UPSTOX_ACCESS_TOKEN",
        "UPSTOX_ACCESS_TOKEN",
        "FUZZY_JOURNEY_UPSTOX_ANALYTICS_TOKEN",
        "UPSTOX_ANALYTICS_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)

    # 1. Exact documented command auto-loads ./.env and writes to FUZZY_JOURNEY_DATA_DIR.
    #    Historical date 2026-12-01 with today's BOD snapshot holds 15:15..15:25 unclassified.
    monkeypatch.setattr(cli, "UpstoxProvider", _make_mock_provider_class(valid_candles))
    rc = cli.main(
        [
            "--symbol",
            "RELIANCE",
            "--interval",
            "5m",
            "--from-date",
            "2026-12-01",
            "--to-date",
            "2026-12-01",
            "--smoke-test",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert "dummy-dotenv-analytics-token" not in captured.out
    assert "dummy-dotenv-analytics-token" not in captured.err
    payload = json.loads(captured.out)
    assert payload["output_dir_source"] == "config_data_dir"
    assert payload["output_dir"] == str(configured_dir)
    assert payload["token_source"] == "UPSTOX_ANALYTICS_TOKEN"
    assert payload["cas_eligible"] is False
    assert payload["cas_eligible_status"] == "not_eligible"
    assert payload["historical_cas_eligibility_status"] == "NOT_ASSESSED"
    assert payload["session_classification_version"] == "2.0"
    assert payload["session_schedule_ids"] == ["nse_eq_unconfirmed_cas_2026_08_03_to_2026_12_06_v2"]
    assert payload["continuous_records"] == 72
    assert payload["closing_auction_records"] == 0
    assert payload["unclassified_extended_records"] == 3
    assert payload["ambiguous_cas_window_count"] == 3
    assert payload["outside_session_count"] == 0
    assert payload["validation_is_valid"] is False
    assert Path(payload["manifest_path"]).is_file()
    assert Path(payload["raw_path"]).is_file()

    # 2. Pre-CAS date (2026-07-31): definitive full 75-bar session even with today's snapshot.
    #    Explicit --output-dir overrides FUZZY_JOURNEY_DATA_DIR; OS env overrides .env.
    pre_cas_candles = _build_descending_day_candles(date(2026, 7, 31))
    monkeypatch.setattr(cli, "UpstoxProvider", _make_mock_provider_class(pre_cas_candles))
    monkeypatch.setenv("FUZZY_JOURNEY_DATA_DIR", str(tmp_path / "env-override"))
    rc2 = cli.main(
        [
            "--instrument-key",
            "NSE_EQ|INE002A01018",
            "--interval",
            "5m",
            "--from-date",
            "2026-07-31",
            "--to-date",
            "2026-07-31",
            "--output-dir",
            str(override_dir),
        ]
    )
    captured2 = capsys.readouterr()
    assert rc2 == 0
    payload2 = json.loads(captured2.out)
    assert payload2["output_dir_source"] == "cli_override"
    assert payload2["output_dir"] == str(override_dir)
    assert payload2["historical_cas_eligibility_status"] == "NOT_APPLICABLE"
    assert payload2["session_schedule_ids"] == ["nse_eq_pre_cas_v2"]
    assert payload2["continuous_records"] == 75
    assert payload2["unclassified_extended_records"] == 0
    assert payload2["validation_is_valid"] is True

    # 3. Direct non-NSE_EQ key rejected.
    rc_bad_key = cli.main(
        [
            "--instrument-key",
            "NSE_FO|12345",
            "--interval",
            "5m",
            "--from-date",
            "2026-12-01",
            "--to-date",
            "2026-12-01",
        ]
    )
    assert rc_bad_key == 1
    capsys.readouterr()

    # 3b. Symbol / instrument_key mismatch rejected (both valid NSE_EQ keys, different stocks).
    rc_mismatch = cli.main(
        [
            "--symbol",
            "RELIANCE",
            "--instrument-key",
            "NSE_EQ|INE009A01021",
            "--interval",
            "5m",
            "--from-date",
            "2026-12-01",
            "--to-date",
            "2026-12-01",
        ]
    )
    assert rc_mismatch == 2
    assert "does not match" in capsys.readouterr().err

    # 4. Empty candles response exits non-zero.
    monkeypatch.setattr(cli, "UpstoxProvider", _make_mock_provider_class(empty_candles))
    rc_empty = cli.main(
        [
            "--symbol",
            "RELIANCE",
            "--interval",
            "5m",
            "--from-date",
            "2026-12-01",
            "--to-date",
            "2026-12-01",
            "--smoke-test",
        ]
    )
    captured_empty = capsys.readouterr()
    assert rc_empty == 1
    empty_summary = json.loads(captured_empty.out)
    assert empty_summary["validation_is_valid"] is False
    assert empty_summary["coverage_status"] == "NO_DATA"


@pytest.mark.integration
def test_cli_instruments_only_fallback_and_malformed_dotenv_and_missing_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = _load_cli_module()
    instruments_gz = _build_mock_instruments_gz()
    watchlist = tmp_path / "watchlist.yaml"
    watchlist.write_text(
        "exchange: NSE\nsegment: NSE_EQ\ninstrument_type: EQ\nsymbols:\n  - RELIANCE\n",
        encoding="utf-8",
    )

    class _MockInstrumentsProvider(UpstoxProvider):
        def __init__(self, **kwargs: object) -> None:
            def handler(request: httpx.Request) -> httpx.Response:
                return httpx.Response(200, content=instruments_gz)

            super().__init__(transport=httpx.MockTransport(handler))

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FUZZY_JOURNEY_ENV", raising=False)
    monkeypatch.delenv("FUZZY_JOURNEY_DATA_DIR", raising=False)
    monkeypatch.setattr(cli, "UpstoxProvider", _MockInstrumentsProvider)

    rc = cli.main(["--instruments-only", "--watchlist", str(watchlist)])
    captured = capsys.readouterr()
    assert rc == 0
    out = json.loads(captured.out)
    assert out["output_dir_source"] == "fallback_default"
    assert out["resolved_count"] == 1
    assert out["cas_eligible_counts"]["eligible"] == 1
    assert out["cas_eligible_counts"]["not_eligible"] == 1
    assert out["resolved"]["RELIANCE"]["cas_eligible"] is False
    assert out["resolved"]["RELIANCE"]["cas_eligible_status"] == "not_eligible"

    # Missing .env with required config vars still stops safely with NOT_VERIFIED.
    def _run_subprocess(
        args: Sequence[str], env: dict[str, str]
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(CLI_SCRIPT), *args],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    res_missing = _run_subprocess(
        [
            "--symbol",
            "RELIANCE",
            "--interval",
            "5m",
            "--from-date",
            "2026-12-01",
            "--to-date",
            "2026-12-02",
            "--smoke-test",
        ],
        env={
            "PATH": "/usr/bin:/bin",
            "FUZZY_JOURNEY_ENV": "test",
            "FUZZY_JOURNEY_DATA_DIR": str(tmp_path),
        },
    )
    assert res_missing.returncode == 2
    payload = json.loads(res_missing.stderr)
    assert payload["status"] == "NOT_VERIFIED"
    assert "UPSTOX_ANALYTICS_TOKEN" in payload["expected_env_vars"]

    # Malformed .env fails loudly without echoing raw secret-like line.
    (tmp_path / ".env").write_text("MALFORMED_LINE_SECRET_MARKER\n", encoding="utf-8")
    res_bad = _run_subprocess(
        ["--instruments-only"],
        env={"PATH": "/usr/bin:/bin"},
    )
    assert res_bad.returncode == 2
    assert "SECRET_MARKER" not in res_bad.stderr
