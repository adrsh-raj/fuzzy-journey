"""Unit tests for UpstoxProvider origin pinning, key scope, retries, and secret safety."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, date, datetime
from email.utils import format_datetime

import httpx
import pytest

from fuzzy_journey.config import SecretValue
from fuzzy_journey.data.models import InstrumentRecord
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


class _ChunkedBody(httpx.SyncByteStream):
    """Chunked test body without a Content-Length header."""

    def __iter__(self) -> Iterator[bytes]:
        yield b"x" * 80
        yield b"y" * 80

    def close(self) -> None:
        return None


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
)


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
@pytest.mark.parametrize(
    "bad_base_url",
    [
        "http://api.upstox.com",
        "https://attacker.example",
        "https://api.upstox.com@attacker.example",
        "https://api.upstox.com:8443",
        "https://api.upstox.com/v2",
        "https://api.upstox.com?x=1",
        "https://api.upstox.com#frag",
    ],
)
def test_provider_construction_rejects_hostile_base_url_before_http(bad_base_url: str) -> None:
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200)

    with pytest.raises(ProviderContractError):
        UpstoxProvider(
            access_token=DEMO_TOKEN,
            base_url=bad_base_url,
            transport=httpx.MockTransport(handler),
        )
    assert called is False


@pytest.mark.unit
def test_provider_construction_rejects_arbitrary_instruments_url() -> None:
    with pytest.raises(ProviderContractError):
        UpstoxProvider(instruments_url="https://attacker.example/NSE.json.gz")


@pytest.mark.unit
def test_validate_historical_request_bounds_and_nse_eq_key_format() -> None:
    assert validate_historical_request(
        instrument_key="NSE_EQ|INE002A01018",
        interval="5m",
        from_date=date(2025, 1, 1),
        to_date=date(2025, 1, 31),
    ) == ("minutes", "5")

    for bad_key in ("NSE_FO|12345", "NSE_INDEX|Nifty 50", "BSE_EQ|INE002A01018", "BAD"):
        with pytest.raises(ProviderContractError):
            validate_historical_request(
                instrument_key=bad_key,
                interval="5m",
                from_date=date(2025, 1, 1),
                to_date=date(2025, 1, 2),
            )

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
def test_historical_fetch_rejects_unknown_nse_eq_key_without_http_call() -> None:
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, content=_sample_v3_body())

    with (
        UpstoxProvider(
            access_token=DEMO_TOKEN,
            transport=httpx.MockTransport(handler),
        ) as provider,
        pytest.raises(ProviderContractError, match="not found"),
    ):
        provider.get_historical_candles(
            instrument_key="NSE_EQ|INE999A99999",
            interval="5m",
            from_date=date(2026, 12, 1),
            to_date=date(2026, 12, 2),
            instruments=[RELIANCE],
        )
    assert called is False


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
            instruments=[RELIANCE],
        )

    assert len(captured) == 1
    assert captured[0].url.host == "api.upstox.com"
    assert captured[0].url.raw_path == (
        b"/v3/historical-candle/NSE_EQ%7CINE002A01018/minutes/5/2026-12-05/2026-12-01"
    )
    assert captured[0].headers["Authorization"] == f"Bearer {DEMO_TOKEN.get_secret_value()}"
    assert result.http_status == 200
    assert len(result.candles) == 2
    assert result.candles[0].open_interest == 0
    assert result.candles[1].open_interest is None


@pytest.mark.unit
def test_historical_response_is_bounded_while_streaming_without_content_length() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_ChunkedBody())

    with (
        UpstoxProvider(
            access_token=DEMO_TOKEN,
            transport=httpx.MockTransport(handler),
            max_historical_response_bytes=100,
        ) as provider,
        pytest.raises(ProviderContractError, match="100-byte limit"),
    ):
        provider.get_historical_candles(
            instrument_key="NSE_EQ|INE002A01018",
            interval="5m",
            from_date=date(2026, 12, 1),
            to_date=date(2026, 12, 2),
            instruments=[RELIANCE],
        )


@pytest.mark.unit
def test_response_size_limits_require_positive_integers() -> None:
    for invalid in (0, -1, True, 1.5):
        with pytest.raises(ProviderContractError, match="positive integer"):
            UpstoxProvider(max_historical_response_bytes=invalid)  # type: ignore[arg-type]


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
            instruments=[RELIANCE],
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
            instruments=[RELIANCE],
        )

    assert attempts == 1
    assert DEMO_TOKEN.get_secret_value() not in str(exc_info.value)


@pytest.mark.unit
def test_429_retry_after_delta_http_date_invalid_negative_and_over_ceiling() -> None:
    fixed_now = datetime(2026, 12, 31, 14, 0, 0, tzinfo=UTC)

    # 1. Numeric delta-seconds respected verbatim.
    sleeps: list[float] = []
    calls = 0

    def handler_delta(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "4"})
        return httpx.Response(200, content=_sample_v3_body())

    with UpstoxProvider(
        access_token=DEMO_TOKEN,
        transport=httpx.MockTransport(handler_delta),
        max_retries=2,
        sleep_fn=sleeps.append,
        now_fn=lambda: fixed_now,
    ) as provider:
        provider.get_historical_candles(
            instrument_key="NSE_EQ|INE002A01018",
            interval="5m",
            from_date=date(2026, 12, 1),
            to_date=date(2026, 12, 2),
            instruments=[RELIANCE],
        )
    assert sleeps == [4.0]

    # 2. HTTP-date Retry-After respected accurately.
    target_date = format_datetime(datetime(2026, 12, 31, 14, 0, 12, tzinfo=UTC), usegmt=True)
    sleeps_date: list[float] = []
    date_calls = 0

    def handler_date(request: httpx.Request) -> httpx.Response:
        nonlocal date_calls
        date_calls += 1
        if date_calls == 1:
            return httpx.Response(429, headers={"Retry-After": target_date})
        return httpx.Response(200, content=_sample_v3_body())

    with UpstoxProvider(
        access_token=DEMO_TOKEN,
        transport=httpx.MockTransport(handler_date),
        max_retries=2,
        sleep_fn=sleeps_date.append,
        now_fn=lambda: fixed_now,
    ) as provider:
        provider.get_historical_candles(
            instrument_key="NSE_EQ|INE002A01018",
            interval="5m",
            from_date=date(2026, 12, 1),
            to_date=date(2026, 12, 2),
            instruments=[RELIANCE],
        )
    assert sleeps_date == [12.0]

    # 3. Over-ceiling Retry-After MUST STOP immediately without early retry or sleep!
    over_calls = 0
    over_sleeps: list[float] = []

    def handler_over_ceiling(request: httpx.Request) -> httpx.Response:
        nonlocal over_calls
        over_calls += 1
        return httpx.Response(429, headers={"Retry-After": "999"})

    with (
        UpstoxProvider(
            access_token=DEMO_TOKEN,
            transport=httpx.MockTransport(handler_over_ceiling),
            max_retries=3,
            max_retry_after_seconds=5.0,
            sleep_fn=over_sleeps.append,
            now_fn=lambda: fixed_now,
        ) as provider,
        pytest.raises(RateLimitError, match="exceeds configured ceiling"),
    ):
        provider.get_historical_candles(
            instrument_key="NSE_EQ|INE002A01018",
            interval="5m",
            from_date=date(2026, 12, 1),
            to_date=date(2026, 12, 2),
            instruments=[RELIANCE],
        )
    assert over_calls == 1
    assert over_sleeps == []

    # 4. Invalid and negative headers fall back to bounded exponential backoff.
    for bad_header in ("not-a-date", "-10"):
        bad_sleeps: list[float] = []
        bad_calls = 0

        def handler_bad(request: httpx.Request, h: str = bad_header) -> httpx.Response:
            nonlocal bad_calls
            bad_calls += 1
            return httpx.Response(429, headers={"Retry-After": h})

        with (
            UpstoxProvider(
                access_token=DEMO_TOKEN,
                transport=httpx.MockTransport(handler_bad),
                max_retries=2,
                backoff_base_seconds=0.5,
                sleep_fn=bad_sleeps.append,
                now_fn=lambda: fixed_now,
            ) as provider,
            pytest.raises(RateLimitError, match="exceeded after 3 attempts"),
        ):
            provider.get_historical_candles(
                instrument_key="NSE_EQ|INE002A01018",
                interval="5m",
                from_date=date(2026, 12, 1),
                to_date=date(2026, 12, 2),
                instruments=[RELIANCE],
            )
        assert bad_calls == 3
        assert bad_sleeps == [0.5, 1.0]


@pytest.mark.unit
def test_5xx_uses_bounded_exponential_retries() -> None:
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
            instruments=[RELIANCE],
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
