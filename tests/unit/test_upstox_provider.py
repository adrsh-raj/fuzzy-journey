"""Unit tests for UpstoxProvider contract validation, retries, and secret safety."""

from __future__ import annotations

import json
from datetime import date

import httpx
import pytest

from fuzzy_journey.config import SecretValue
from fuzzy_journey.data.providers import (
    AuthenticationError,
    PermissionDeniedError,
    ProviderContractError,
    RateLimitError,
    TransientProviderError,
    UpstoxProvider,
    parse_historical_response,
    validate_historical_request,
)

DEMO_TOKEN = SecretValue("demo-bearer-token-never-leak")


def _sample_v3_body() -> bytes:
    payload = {
        "status": "success",
        "data": {
            "candles": [
                ["2026-12-01T09:15:00+05:30", 100.0, 101.5, 99.5, 101.0, 1500, 0],
                ["2026-12-01T09:20:00+05:30", 101.0, 102.0, 100.5, 101.8, 1200],
            ]
        },
    }
    return json.dumps(payload).encode("utf-8")


@pytest.mark.unit
def test_validate_historical_request_bounds() -> None:
    assert validate_historical_request(
        instrument_key="NSE_EQ|INE002A01018",
        interval="5m",
        from_date=date(2025, 1, 1),
        to_date=date(2025, 1, 31),
    ) == ("minutes", "5")

    with pytest.raises(ProviderContractError, match="5m"):
        validate_historical_request(
            instrument_key="NSE_EQ|INE002A01018",
            interval="1m",
            from_date=date(2025, 1, 1),
            to_date=date(2025, 1, 2),
        )
    with pytest.raises(ProviderContractError, match="2022-01-01"):
        validate_historical_request(
            instrument_key="NSE_EQ|INE002A01018",
            interval="5m",
            from_date=date(2021, 12, 31),
            to_date=date(2022, 1, 5),
        )
    with pytest.raises(ProviderContractError, match="one-month"):
        validate_historical_request(
            instrument_key="NSE_EQ|INE002A01018",
            interval="5m",
            from_date=date(2025, 1, 1),
            to_date=date(2025, 2, 1),
        )


@pytest.mark.unit
def test_historical_fetch_url_encodes_key_and_never_exposes_token() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, content=_sample_v3_body())

    with UpstoxProvider(
        access_token=DEMO_TOKEN,
        transport=httpx.MockTransport(handler),
    ) as provider:
        assert DEMO_TOKEN.get_secret_value() not in repr(provider)
        result = provider.get_historical_candles(
            instrument_key="NSE_EQ|INE002A01018",
            interval="5m",
            from_date=date(2026, 12, 1),
            to_date=date(2026, 12, 5),
        )

    assert len(captured) == 1
    assert captured[0].url.raw_path == (
        b"/v3/historical-candle/NSE_EQ%7CINE002A01018/minutes/5/2026-12-05/2026-12-01"
    )
    assert captured[0].headers["Authorization"] == f"Bearer {DEMO_TOKEN.get_secret_value()}"
    assert result.http_status == 200
    assert len(result.candles) == 2
    assert result.candles[0].open_interest == 0
    assert result.candles[1].open_interest is None


@pytest.mark.unit
def test_missing_token_stops_before_any_http_call() -> None:
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, content=_sample_v3_body())

    with (
        UpstoxProvider(
            access_token=None,
            transport=httpx.MockTransport(handler),
        ) as provider,
        pytest.raises(AuthenticationError, match="missing"),
    ):
        provider.get_historical_candles(
            instrument_key="NSE_EQ|INE002A01018",
            interval="5m",
            from_date=date(2026, 12, 1),
            to_date=date(2026, 12, 2),
        )
    assert called is False


@pytest.mark.unit
@pytest.mark.parametrize(
    ("status_code", "exc_cls"),
    [
        (401, AuthenticationError),
        (403, PermissionDeniedError),
        (400, ProviderContractError),
    ],
)
def test_non_retryable_http_errors_stop_immediately_and_redact(
    status_code: int, exc_cls: type[Exception]
) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        body = {
            "status": "error",
            "errors": [
                {
                    "errorCode": "UDAPI1020",
                    "message": f"failed with {DEMO_TOKEN.get_secret_value()}",
                }
            ],
        }
        return httpx.Response(status_code, json=body)

    with (
        UpstoxProvider(
            access_token=DEMO_TOKEN,
            transport=httpx.MockTransport(handler),
            max_retries=3,
        ) as provider,
        pytest.raises(exc_cls) as exc_info,
    ):
        provider.get_historical_candles(
            instrument_key="NSE_EQ|INE002A01018",
            interval="5m",
            from_date=date(2026, 12, 1),
            to_date=date(2026, 12, 2),
        )

    assert attempts == 1
    assert DEMO_TOKEN.get_secret_value() not in str(exc_info.value)


@pytest.mark.unit
def test_429_respects_retry_after_and_5xx_uses_bounded_retries() -> None:
    sleeps: list[float] = []
    calls = 0

    def handler_429(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return httpx.Response(200, content=_sample_v3_body())

    with UpstoxProvider(
        access_token=DEMO_TOKEN,
        transport=httpx.MockTransport(handler_429),
        max_retries=2,
        sleep_fn=sleeps.append,
    ) as provider:
        result = provider.get_historical_candles(
            instrument_key="NSE_EQ|INE002A01018",
            interval="5m",
            from_date=date(2026, 12, 1),
            to_date=date(2026, 12, 2),
        )
    assert len(result.candles) == 2
    assert sleeps == [2.0]

    always_429_calls = 0

    def handler_always_429(request: httpx.Request) -> httpx.Response:
        nonlocal always_429_calls
        always_429_calls += 1
        return httpx.Response(429, headers={"Retry-After": "999"})

    sleeps_cap: list[float] = []
    with (
        UpstoxProvider(
            access_token=DEMO_TOKEN,
            transport=httpx.MockTransport(handler_always_429),
            max_retries=2,
            max_retry_after_seconds=5.0,
            sleep_fn=sleeps_cap.append,
        ) as provider,
        pytest.raises(RateLimitError),
    ):
        provider.get_historical_candles(
            instrument_key="NSE_EQ|INE002A01018",
            interval="5m",
            from_date=date(2026, 12, 1),
            to_date=date(2026, 12, 2),
        )
    assert always_429_calls == 3
    assert sleeps_cap == [5.0, 5.0]

    sleeps_5xx: list[float] = []
    calls_5xx = 0

    def handler_5xx(request: httpx.Request) -> httpx.Response:
        nonlocal calls_5xx
        calls_5xx += 1
        return httpx.Response(503)

    with (
        UpstoxProvider(
            access_token=DEMO_TOKEN,
            transport=httpx.MockTransport(handler_5xx),
            max_retries=2,
            backoff_base_seconds=0.5,
            sleep_fn=sleeps_5xx.append,
        ) as provider,
        pytest.raises(TransientProviderError),
    ):
        provider.get_historical_candles(
            instrument_key="NSE_EQ|INE002A01018",
            interval="5m",
            from_date=date(2026, 12, 1),
            to_date=date(2026, 12, 2),
        )
    assert calls_5xx == 3
    assert sleeps_5xx == [0.5, 1.0]


@pytest.mark.unit
@pytest.mark.parametrize(
    "bad_body",
    [
        b"not-json",
        b'{"status": "error", "data": {"candles": []}}',
        b'{"status": "success", "data": {"candles": "oops"}}',
        b'{"status": "success", "data": {"candles": [["bad-ts", 1, 2, 1, 2, 10]]}}',
        (
            b'{"status": "success", "data": {"candles": '
            b'[["2026-12-01T09:15:00+05:30", true, 2, 1, 2, 10]]}}'
        ),
    ],
)
def test_parse_historical_response_rejects_malformed_payloads(bad_body: bytes) -> None:
    with pytest.raises(ProviderContractError):
        parse_historical_response(bad_body)
