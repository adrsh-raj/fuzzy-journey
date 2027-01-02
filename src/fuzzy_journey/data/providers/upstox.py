"""Upstox API v3 read-only provider adapter (instruments BOD JSON + historical candles).

Verified API contract (Phase 1):
- Historical Candle V3:
  GET /v3/historical-candle/{instrument_key}/{unit}/{interval}/{to_date}/{from_date}
  Initial Phase 1 scope uses unit='minutes' and interval='5' (5m).
- Origin pinned strictly to https://api.upstox.com (prevents Bearer token exfiltration).
- Authentication: Authorization: Bearer <ACCESS_TOKEN or ANALYTICS_TOKEN> (never logged).
- Minute historical availability starts January 2022.
- Maximum retrieval window for 1-15 minute intervals is 1 month per request.
- Documented rate limits: 50 req/s, 500 req/min, 2000 req/30 min.
- BOD NSE Instrument Master (public JSON.gz, pinned to official Upstox URLs):
  https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz
- Corporate-action adjustment policy for /v3/historical-candle is recorded as
  'unconfirmed' until verified against known split/bonus ex-dates.
"""

from __future__ import annotations

import calendar
import json
import math
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from types import TracebackType
from urllib.parse import quote

import httpx

from fuzzy_journey.config.settings import (
    DEFAULT_UPSTOX_BASE_URL,
    DEFAULT_UPSTOX_INSTRUMENTS_URL,
    SecretValue,
    redact_secrets,
    validate_upstox_base_url,
    validate_upstox_instruments_url,
)
from fuzzy_journey.data.instruments.index_master import (
    parse_index_master,
    resolve_index_instrument_by_key,
    validate_nse_index_instrument_key_format,
)
from fuzzy_journey.data.instruments.master import (
    InstrumentResolutionError,
    parse_instrument_master,
    resolve_instrument,
    resolve_instrument_by_key,
    validate_nse_eq_instrument_key_format,
)
from fuzzy_journey.data.models import (
    INDEX_VOLUME_OBSERVED_POSITIVE,
    INDEX_VOLUME_OMITTED,
    INDEX_VOLUME_PROVIDER_ZERO_PLACEHOLDER,
    CandleRecord,
    HistoricalFetchResult,
    IndexCandleRecord,
    IndexHistoricalFetchResult,
    IndexInstrumentFetchResult,
    IndexInstrumentRecord,
    InstrumentFetchResult,
    InstrumentRecord,
    ProviderMetadata,
)
from fuzzy_journey.data.providers.base import (
    AuthenticationError,
    PermissionDeniedError,
    ProviderContractError,
    RateLimitError,
    TransientProviderError,
)

UPSTOX_PROVIDER_NAME = "upstox"
UPSTOX_API_VERSION = "v3"
UPSTOX_EXCHANGE_TIMEZONE = "Asia/Kolkata"
UPSTOX_HISTORICAL_ENDPOINT_TEMPLATE = (
    "/v3/historical-candle/{instrument_key}/minutes/{interval}/{to_date}/{from_date}"
)
UPSTOX_MIN_MINUTE_HISTORY_DATE = date(2022, 1, 1)
UPSTOX_RATE_LIMITS: dict[str, int] = {
    "requests_per_second": 50,
    "requests_per_minute": 500,
    "requests_per_30_minutes": 2000,
}
UPSTOX_ADJUSTMENT_STATUS = "unconfirmed"

DEFAULT_TIMEOUT = httpx.Timeout(connect=5.0, read=20.0, write=10.0, pool=5.0)
DEFAULT_MAX_HISTORICAL_RESPONSE_BYTES = 32 * 1024 * 1024
DEFAULT_MAX_INSTRUMENT_RESPONSE_BYTES = 128 * 1024 * 1024
_MAX_ERROR_RESPONSE_BYTES = 64 * 1024
_RESPONSE_CHUNK_BYTES = 64 * 1024


def _read_response_body(
    response: httpx.Response,
    *,
    max_bytes: int,
    context: str,
    truncate: bool = False,
) -> bytes:
    """Read a streaming response under a hard decoded-byte limit."""
    content_length = response.headers.get("Content-Length")
    if content_length is not None:
        try:
            declared_length = int(content_length)
        except ValueError:
            declared_length = None
        if declared_length is not None and declared_length < 0:
            raise ProviderContractError(f"{context} returned a negative Content-Length.")
        if declared_length is not None and declared_length > max_bytes and not truncate:
            raise ProviderContractError(
                f"{context} response exceeds the configured {max_bytes}-byte limit."
            )
    body = bytearray()
    for chunk in response.iter_bytes(chunk_size=_RESPONSE_CHUNK_BYTES):
        remaining = max_bytes - len(body)
        if len(chunk) > remaining:
            if not truncate:
                raise ProviderContractError(
                    f"{context} response exceeds the configured {max_bytes}-byte limit."
                )
            body.extend(chunk[:remaining])
            break
        body.extend(chunk)
    return bytes(body)


def _add_one_calendar_month(value: date) -> date:
    year = value.year + (1 if value.month == 12 else 0)
    month = 1 if value.month == 12 else value.month + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(value.day, last_day))


def validate_historical_request(
    *,
    instrument_key: str,
    interval: str,
    from_date: date,
    to_date: date,
) -> tuple[str, str]:
    """Validate Phase 1 Upstox V3 historical request parameters.

    Enforces ``NSE_EQ|<ISIN>`` key format, ``5m`` interval, January 2022+ floor,
    and maximum one-month inclusive retrieval window.
    Returns ``(unit, interval_value)`` for the V3 path template.
    """
    try:
        validate_nse_eq_instrument_key_format(instrument_key)
    except InstrumentResolutionError as exc:
        raise ProviderContractError(str(exc)) from exc
    if interval.strip() != "5m":
        raise ProviderContractError("Only interval '5m' is supported in Phase 1.")
    if from_date > to_date:
        raise ProviderContractError(
            f"from_date ({from_date.isoformat()}) exceeds to_date ({to_date.isoformat()})."
        )
    if from_date < UPSTOX_MIN_MINUTE_HISTORY_DATE:
        raise ProviderContractError(
            f"Upstox minute historical data starts {UPSTOX_MIN_MINUTE_HISTORY_DATE.isoformat()}."
        )
    if to_date >= _add_one_calendar_month(from_date):
        raise ProviderContractError(
            "Upstox 5-minute requests are limited to a maximum one-month window per request."
        )
    return "minutes", "5"


def _extract_safe_error_summary(response: httpx.Response, secret: SecretValue | None) -> str:
    """Extract documented Upstox errorCode/message safely without headers or tokens."""
    detail = ""
    try:
        payload = response.json()
    except ValueError:
        payload = None

    if isinstance(payload, Mapping):
        errors = payload.get("errors")
        if isinstance(errors, list) and errors:
            parts: list[str] = []
            for err in errors[:3]:
                if isinstance(err, Mapping):
                    code = err.get("errorCode") or err.get("error_code")
                    msg = err.get("message")
                    if isinstance(code, str) and isinstance(msg, str):
                        parts.append(f"{code}: {msg}")
                    elif isinstance(code, str):
                        parts.append(code)
                    elif isinstance(msg, str):
                        parts.append(msg)
            detail = "; ".join(parts)

    summary = f"HTTP {response.status_code}"
    if detail:
        summary = f"{summary} ({detail[:200]})"
    return redact_secrets(summary, [secret])


def _require_utc_iso_timestamp(value: datetime, *, context: str) -> str:
    """Require timezone-aware timestamp before UTC normalization (never assume local TZ)."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ProviderContractError(f"{context} clock returned a naive datetime without timezone.")
    return value.astimezone(UTC).isoformat()


def _parse_retry_after(header_value: str | None, *, now_utc: datetime) -> float | None:
    """Parse RFC 9110 ``Retry-After`` as delta-seconds or HTTP-date without capping.

    Returns non-negative wait seconds, or ``None`` if absent, negative, or malformed.
    Never truncates or reduces a server-requested delay.
    """
    if header_value is None:
        return None
    raw = header_value.strip()
    if not raw:
        return None

    # First try delta-seconds (reject negative, NaN, inf).
    try:
        seconds = float(raw)
    except ValueError:
        pass
    else:
        if not math.isfinite(seconds) or seconds < 0:
            return None
        return seconds

    # Fallback: RFC 9110 HTTP-date.
    try:
        target = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        return None
    if target.tzinfo is None:
        target = target.replace(tzinfo=UTC)
    delta = (target.astimezone(UTC) - now_utc.astimezone(UTC)).total_seconds()
    return max(0.0, delta)


def _require_number(value: object, *, field_name: str, row_index: int) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProviderContractError(
            f"Candle row {row_index} field '{field_name}' must be a number."
        )
    number = float(value)
    if not math.isfinite(number):
        raise ProviderContractError(f"Candle row {row_index} field '{field_name}' must be finite.")
    return number


def _require_int(value: object, *, field_name: str, row_index: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProviderContractError(
            f"Candle row {row_index} field '{field_name}' must be an integer."
        )
    return value


def parse_historical_response(raw_body: bytes) -> tuple[tuple[CandleRecord, ...], tuple[str, ...]]:
    """Parse an Upstox V3 historical candle JSON body preserving received order.

    Returns ``(candles, raw_timestamp_strings)``.
    """
    try:
        payload = json.loads(
            raw_body.decode("utf-8"),
            parse_constant=lambda token: (_ for _ in ()).throw(
                ValueError(f"Invalid JSON constant {token}")
            ),
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ProviderContractError(f"Malformed historical JSON response: {exc}") from exc

    if not isinstance(payload, Mapping):
        raise ProviderContractError("Historical response root must be a JSON object.")
    if payload.get("status") != "success":
        raise ProviderContractError("Historical response status is not 'success'.")

    data = payload.get("data")
    if not isinstance(data, Mapping):
        raise ProviderContractError("Historical response missing 'data' object.")
    raw_candles = data.get("candles")
    if not isinstance(raw_candles, list):
        raise ProviderContractError("Historical response missing 'data.candles' array.")

    candles: list[CandleRecord] = []
    raw_timestamps: list[str] = []
    for index, row in enumerate(raw_candles):
        if not isinstance(row, list) or len(row) < 6:
            raise ProviderContractError(
                f"Candle row {index} must be an array with at least 6 elements."
            )
        raw_ts = row[0]
        if not isinstance(raw_ts, str) or not raw_ts.strip():
            raise ProviderContractError(f"Candle row {index} timestamp must be a non-empty string.")
        try:
            parsed_ts = datetime.fromisoformat(raw_ts.strip())
        except ValueError as exc:
            raise ProviderContractError(
                f"Candle row {index} has unparseable ISO timestamp."
            ) from exc

        if parsed_ts.tzinfo is None or parsed_ts.utcoffset() is None:
            raise ProviderContractError(
                f"Candle row {index} timestamp must include a timezone offset."
            )
        open_interest: int | None = None
        if len(row) >= 7 and row[6] is not None:
            open_interest = _require_int(row[6], field_name="open_interest", row_index=index)
            if open_interest < 0:
                raise ProviderContractError(
                    f"Candle row {index} open_interest must be non-negative."
                )

        open_price = _require_number(row[1], field_name="open", row_index=index)
        high_price = _require_number(row[2], field_name="high", row_index=index)
        low_price = _require_number(row[3], field_name="low", row_index=index)
        close_price = _require_number(row[4], field_name="close", row_index=index)
        volume_value = _require_int(row[5], field_name="volume", row_index=index)
        if volume_value < 0:
            raise ProviderContractError(f"Candle row {index} volume must be non-negative.")
        # Row-level OHLC inequality violations (e.g., real vendor corruption such as
        # HDFCBANK 2024-06-25T09:15:00+05:30 low > open) are deferred to Phase 1
        # validate_candles() and Phase 2 normalizer.py quarantine so raw vendor bytes
        # remain archived verbatim and valid sibling bars in the month are preserved.

        raw_timestamps.append(raw_ts.strip())
        candles.append(
            CandleRecord(
                timestamp=parsed_ts,
                open=open_price,
                high=high_price,
                low=low_price,
                close=close_price,
                volume=volume_value,
                open_interest=open_interest,
            )
        )

    return tuple(candles), tuple(raw_timestamps)


class UpstoxProvider:
    """Read-only Upstox API v3 provider adapter with pinned origins and bounded retries."""

    def __init__(
        self,
        *,
        access_token: SecretValue | None = None,
        base_url: str = DEFAULT_UPSTOX_BASE_URL,
        instruments_url: str = DEFAULT_UPSTOX_INSTRUMENTS_URL,
        timeout: httpx.Timeout = DEFAULT_TIMEOUT,
        max_retries: int = 3,
        backoff_base_seconds: float = 0.5,
        max_retry_after_seconds: float = 60.0,
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], datetime] | None = None,
        max_historical_response_bytes: int = DEFAULT_MAX_HISTORICAL_RESPONSE_BYTES,
        max_instrument_response_bytes: int = DEFAULT_MAX_INSTRUMENT_RESPONSE_BYTES,
    ) -> None:
        if max_retries < 0:
            raise ProviderContractError("max_retries must be non-negative.")
        if max_retry_after_seconds < 0:
            raise ProviderContractError("max_retry_after_seconds must be non-negative.")
        for name, value in (
            ("max_historical_response_bytes", max_historical_response_bytes),
            ("max_instrument_response_bytes", max_instrument_response_bytes),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ProviderContractError(f"{name} must be a positive integer.")
        try:
            validated_base = validate_upstox_base_url(base_url)
            validated_instruments = validate_upstox_instruments_url(instruments_url)
        except ValueError as exc:
            raise ProviderContractError(str(exc)) from exc

        self._access_token = access_token
        self._base_url = validated_base
        self._instruments_url = validated_instruments
        self._max_retries = max_retries
        self._backoff_base = max(0.0, backoff_base_seconds)
        self._max_retry_after = max_retry_after_seconds
        self._max_historical_response_bytes = max_historical_response_bytes
        self._max_instrument_response_bytes = max_instrument_response_bytes
        self._sleep = sleep_fn
        self._now = now_fn if now_fn is not None else (lambda: datetime.now(UTC))
        # follow_redirects=False guarantees Authorization headers never follow redirects.
        self._client = httpx.Client(
            timeout=timeout,
            follow_redirects=False,
            transport=transport,
        )

    def __repr__(self) -> str:
        return (
            f"UpstoxProvider(base_url={self._base_url!r}, "
            f"token_configured={self._access_token is not None})"
        )

    def __enter__(self) -> UpstoxProvider:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Close the underlying HTTP client."""
        self._client.close()

    def get_provider_metadata(self) -> ProviderMetadata:
        """Return non-secret contract metadata describing this Upstox adapter."""
        return ProviderMetadata(
            provider=UPSTOX_PROVIDER_NAME,
            api_version=UPSTOX_API_VERSION,
            base_url=self._base_url,
            instruments_url=self._instruments_url,
            historical_endpoint_template=UPSTOX_HISTORICAL_ENDPOINT_TEMPLATE,
            exchange_timezone=UPSTOX_EXCHANGE_TIMEZONE,
            minute_history_start=UPSTOX_MIN_MINUTE_HISTORY_DATE.isoformat(),
            max_range_note="1 month maximum per request for 1-15 minute intervals",
            rate_limits=dict(UPSTOX_RATE_LIMITS),
            corporate_action_adjustment_status=UPSTOX_ADJUSTMENT_STATUS,
        )

    def _request_with_retries(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        context: str,
        max_response_bytes: int,
    ) -> httpx.Response:
        for attempt in range(self._max_retries + 1):
            try:
                with self._client.stream("GET", url, headers=headers) as streamed:
                    status = streamed.status_code
                    response_content = _read_response_body(
                        streamed,
                        max_bytes=(
                            max_response_bytes if status == 200 else _MAX_ERROR_RESPONSE_BYTES
                        ),
                        context=context,
                        truncate=status != 200,
                    )
                    decoded_headers = streamed.headers.copy()
                    decoded_headers.pop("content-encoding", None)
                    decoded_headers.pop("content-length", None)
                    # iter_bytes() already decodes HTTP Content-Encoding (e.g. gzip),
                    # so forwarding Content-Encoding causes httpx.Response to decode twice.
                    response = httpx.Response(
                        status_code=status,
                        headers=decoded_headers,
                        content=response_content,
                        request=streamed.request,
                    )
            except httpx.HTTPError as exc:
                safe_err = redact_secrets(type(exc).__name__, [self._access_token])
                if attempt >= self._max_retries:
                    raise TransientProviderError(
                        f"{context} failed after {attempt + 1} attempts ({safe_err})."
                    ) from None
                self._sleep(self._backoff_base * (2**attempt))
                continue

            status = response.status_code
            if status == 200:
                return response
            if status == 401:
                summary = _extract_safe_error_summary(response, self._access_token)
                raise AuthenticationError(f"{context} authentication failed: {summary}.")
            if status == 403:
                summary = _extract_safe_error_summary(response, self._access_token)
                raise PermissionDeniedError(f"{context} access denied: {summary}.")
            if status == 429:
                summary = _extract_safe_error_summary(response, self._access_token)
                retry_after = _parse_retry_after(
                    response.headers.get("Retry-After"),
                    now_utc=self._now(),
                )
                if retry_after is not None and retry_after > self._max_retry_after:
                    raise RateLimitError(
                        f"{context} requested Retry-After delay ({retry_after:.1f}s) "
                        f"exceeds configured ceiling ({self._max_retry_after:.1f}s): {summary}."
                    )
                if attempt >= self._max_retries:
                    raise RateLimitError(
                        f"{context} rate limit exceeded after {attempt + 1} attempts: {summary}."
                    )
                wait_seconds = (
                    retry_after if retry_after is not None else self._backoff_base * (2**attempt)
                )
                self._sleep(wait_seconds)
                continue
            if 500 <= status <= 599:
                summary = _extract_safe_error_summary(response, self._access_token)
                if attempt >= self._max_retries:
                    raise TransientProviderError(
                        f"{context} server error after {attempt + 1} attempts: {summary}."
                    )
                self._sleep(self._backoff_base * (2**attempt))
                continue

            summary = _extract_safe_error_summary(response, self._access_token)
            raise ProviderContractError(f"{context} rejected: {summary}.")

        raise TransientProviderError(f"{context} exhausted retry budget.")

    def get_instruments(self) -> InstrumentFetchResult:
        """Download and parse the public Upstox BOD NSE instrument master JSON."""
        response = self._request_with_retries(
            self._instruments_url,
            headers={"Accept": "application/gzip, application/json"},
            context="Upstox instrument master fetch",
            max_response_bytes=self._max_instrument_response_bytes,
        )
        downloaded_at = _require_utc_iso_timestamp(
            self._now(), context="Upstox instrument master fetch"
        )
        raw_body = response.content
        instruments, total_raw = parse_instrument_master(
            raw_body,
            source_url=self._instruments_url,
            downloaded_at=downloaded_at,
        )
        return InstrumentFetchResult(
            instruments=instruments,
            raw_body=raw_body,
            http_status=response.status_code,
            downloaded_at_utc=downloaded_at,
            source_url=self._instruments_url,
            total_raw_records=total_raw,
        )

    def resolve_instrument(
        self,
        symbol: str,
        instruments: Sequence[InstrumentRecord] | None = None,
    ) -> InstrumentRecord:
        """Resolve a trading symbol against provided or freshly fetched NSE EQ master."""
        catalog = instruments if instruments is not None else self.get_instruments().instruments
        return resolve_instrument(symbol, catalog)

    def get_historical_candles(
        self,
        *,
        instrument_key: str,
        interval: str,
        from_date: date,
        to_date: date,
        instruments: Sequence[InstrumentRecord] | None = None,
    ) -> HistoricalFetchResult:
        """Fetch bounded 5-minute historical OHLCV candles for a verified NSE EQ instrument."""
        unit, api_interval = validate_historical_request(
            instrument_key=instrument_key,
            interval=interval,
            from_date=from_date,
            to_date=to_date,
        )
        if self._access_token is None or not self._access_token.get_secret_value().strip():
            raise AuthenticationError(
                "Upstox bearer token is missing. Set FUZZY_JOURNEY_UPSTOX_ACCESS_TOKEN, "
                "UPSTOX_ACCESS_TOKEN, FUZZY_JOURNEY_UPSTOX_ANALYTICS_TOKEN, or "
                "UPSTOX_ANALYTICS_TOKEN in your local environment before historical fetches."
            )

        catalog = instruments if instruments is not None else self.get_instruments().instruments
        try:
            verified = resolve_instrument_by_key(instrument_key, catalog)
        except InstrumentResolutionError as exc:
            raise ProviderContractError(str(exc)) from exc

        encoded_key = quote(verified.instrument_key, safe="")
        endpoint_path = (
            f"/v3/historical-candle/{encoded_key}/{unit}/{api_interval}/"
            f"{to_date.isoformat()}/{from_date.isoformat()}"
        )
        url = f"{self._base_url}{endpoint_path}"
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self._access_token.get_secret_value()}",
        }
        response = self._request_with_retries(
            url,
            headers=headers,
            context="Upstox V3 historical candle fetch",
            max_response_bytes=self._max_historical_response_bytes,
        )
        retrieved_at = _require_utc_iso_timestamp(
            self._now(), context="Upstox V3 historical candle fetch"
        )
        raw_body = response.content
        candles, raw_timestamps = parse_historical_response(raw_body)
        return HistoricalFetchResult(
            candles=candles,
            raw_body=raw_body,
            http_status=response.status_code,
            retrieved_at_utc=retrieved_at,
            endpoint_identifier=UPSTOX_HISTORICAL_ENDPOINT_TEMPLATE,
            instrument_key=verified.instrument_key,
            interval=interval.strip(),
            from_date=from_date.isoformat(),
            to_date=to_date.isoformat(),
            raw_timestamps=raw_timestamps,
        )

    def get_index_instruments(self) -> IndexInstrumentFetchResult:
        """Download and parse the public Upstox BOD master for ``NSE_INDEX/INDEX/NSE`` only."""
        response = self._request_with_retries(
            self._instruments_url,
            headers={"Accept": "application/gzip, application/json"},
            context="Upstox index master fetch",
            max_response_bytes=self._max_instrument_response_bytes,
        )
        downloaded_at = _require_utc_iso_timestamp(self._now(), context="Upstox index master fetch")
        raw_body = response.content
        indices, total_raw = parse_index_master(
            raw_body,
            source_url=self._instruments_url,
            downloaded_at=downloaded_at,
        )
        return IndexInstrumentFetchResult(
            instruments=indices,
            raw_body=raw_body,
            http_status=response.status_code,
            downloaded_at_utc=downloaded_at,
            source_url=self._instruments_url,
            total_raw_records=total_raw,
        )

    def get_index_historical_candles(
        self,
        *,
        instrument_key: str,
        interval: str,
        from_date: date,
        to_date: date,
        indices: Sequence[IndexInstrumentRecord] | None = None,
    ) -> IndexHistoricalFetchResult:
        """Fetch bounded 5-minute historical price bars for a verified ``NSE_INDEX`` key."""
        unit, api_interval = validate_index_historical_request(
            instrument_key=instrument_key,
            interval=interval,
            from_date=from_date,
            to_date=to_date,
        )
        if self._access_token is None or not self._access_token.get_secret_value().strip():
            raise AuthenticationError(
                "Upstox bearer token is missing. Set UPSTOX_ANALYTICS_TOKEN or "
                "UPSTOX_ACCESS_TOKEN in your local environment before historical fetches."
            )

        catalog = indices if indices is not None else self.get_index_instruments().instruments
        try:
            verified = resolve_index_instrument_by_key(instrument_key, catalog)
        except InstrumentResolutionError as exc:
            raise ProviderContractError(str(exc)) from exc

        encoded_key = quote(verified.instrument_key, safe="")
        endpoint_path = (
            f"/v3/historical-candle/{encoded_key}/{unit}/{api_interval}/"
            f"{to_date.isoformat()}/{from_date.isoformat()}"
        )
        url = f"{self._base_url}{endpoint_path}"
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self._access_token.get_secret_value()}",
        }
        response = self._request_with_retries(
            url,
            headers=headers,
            context="Upstox V3 historical index candle fetch",
            max_response_bytes=self._max_historical_response_bytes,
        )
        retrieved_at = _require_utc_iso_timestamp(
            self._now(), context="Upstox V3 historical index candle fetch"
        )
        raw_body = response.content
        candles, raw_timestamps = parse_index_historical_response(raw_body)
        return IndexHistoricalFetchResult(
            candles=candles,
            raw_body=raw_body,
            http_status=response.status_code,
            retrieved_at_utc=retrieved_at,
            endpoint_identifier=UPSTOX_HISTORICAL_ENDPOINT_TEMPLATE,
            instrument_key=verified.instrument_key,
            interval=interval.strip(),
            from_date=from_date.isoformat(),
            to_date=to_date.isoformat(),
            raw_timestamps=raw_timestamps,
        )


def validate_index_historical_request(
    *,
    instrument_key: str,
    interval: str,
    from_date: date,
    to_date: date,
) -> tuple[str, str]:
    """Validate Upstox V3 historical request parameters for ``NSE_INDEX`` series."""
    try:
        validate_nse_index_instrument_key_format(instrument_key)
    except InstrumentResolutionError as exc:
        raise ProviderContractError(str(exc)) from exc
    if interval.strip() != "5m":
        raise ProviderContractError("Only interval '5m' is supported.")
    if from_date > to_date:
        raise ProviderContractError(
            f"from_date ({from_date.isoformat()}) exceeds to_date ({to_date.isoformat()})."
        )
    if from_date < UPSTOX_MIN_MINUTE_HISTORY_DATE:
        raise ProviderContractError(
            f"Upstox minute historical data starts {UPSTOX_MIN_MINUTE_HISTORY_DATE.isoformat()}."
        )
    if to_date >= _add_one_calendar_month(from_date):
        raise ProviderContractError(
            "Upstox 5-minute requests are limited to a maximum one-month window per request."
        )
    return "minutes", "5"


def parse_index_historical_response(
    raw_body: bytes,
) -> tuple[tuple[IndexCandleRecord, ...], tuple[str, ...]]:
    """Parse an Upstox V3 index candle payload without fabricating share volume or OI.

    Upstox returns literal ``0`` placeholders for index volume and open interest
    (verified live on ``NSE_INDEX|Nifty 50`` 2027-01-01). Zero placeholders and
    omitted/null values both normalize to ``None`` with explicit availability tags;
    positive values (if ever emitted) are preserved verbatim for audit.
    """
    try:
        payload = json.loads(
            raw_body.decode("utf-8"),
            parse_constant=lambda token: (_ for _ in ()).throw(
                ValueError(f"Invalid JSON constant {token}")
            ),
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ProviderContractError(f"Malformed historical index JSON response: {exc}") from exc

    if not isinstance(payload, Mapping):
        raise ProviderContractError("Historical index response root must be a JSON object.")
    if payload.get("status") != "success":
        raise ProviderContractError("Historical index response status is not 'success'.")
    data = payload.get("data")
    if not isinstance(data, Mapping):
        raise ProviderContractError("Historical index response missing 'data' object.")
    raw_candles = data.get("candles")
    if not isinstance(raw_candles, list):
        raise ProviderContractError("Historical index response missing 'data.candles' array.")

    candles: list[IndexCandleRecord] = []
    raw_timestamps: list[str] = []
    for index, row in enumerate(raw_candles):
        if not isinstance(row, list) or len(row) < 5:
            raise ProviderContractError(
                f"Index candle row {index} must be an array with at least 5 elements."
            )
        raw_ts = row[0]
        if not isinstance(raw_ts, str) or not raw_ts.strip():
            raise ProviderContractError(
                f"Index candle row {index} timestamp must be a non-empty string."
            )
        try:
            parsed_ts = datetime.fromisoformat(raw_ts.strip())
        except ValueError as exc:
            raise ProviderContractError(
                f"Index candle row {index} has unparseable ISO timestamp."
            ) from exc
        if parsed_ts.tzinfo is None or parsed_ts.utcoffset() is None:
            raise ProviderContractError(
                f"Index candle row {index} timestamp must include a timezone offset."
            )

        open_price = _require_number(row[1], field_name="open", row_index=index)
        high_price = _require_number(row[2], field_name="high", row_index=index)
        low_price = _require_number(row[3], field_name="low", row_index=index)
        close_price = _require_number(row[4], field_name="close", row_index=index)

        raw_vol = row[5] if len(row) >= 6 else None
        if raw_vol is None:
            volume_val: int | None = None
            vol_avail = INDEX_VOLUME_OMITTED
        else:
            parsed_vol = _require_int(raw_vol, field_name="volume", row_index=index)
            if parsed_vol < 0:
                raise ProviderContractError(
                    f"Index candle row {index} volume must be non-negative."
                )
            if parsed_vol == 0:
                volume_val = None
                vol_avail = INDEX_VOLUME_PROVIDER_ZERO_PLACEHOLDER
            else:
                volume_val = parsed_vol
                vol_avail = INDEX_VOLUME_OBSERVED_POSITIVE

        raw_oi = row[6] if len(row) >= 7 else None
        if raw_oi is None:
            oi_val: int | None = None
            oi_avail = INDEX_VOLUME_OMITTED
        else:
            parsed_oi = _require_int(raw_oi, field_name="open_interest", row_index=index)
            if parsed_oi < 0:
                raise ProviderContractError(
                    f"Index candle row {index} open_interest must be non-negative."
                )
            if parsed_oi == 0:
                oi_val = None
                oi_avail = INDEX_VOLUME_PROVIDER_ZERO_PLACEHOLDER
            else:
                oi_val = parsed_oi
                oi_avail = INDEX_VOLUME_OBSERVED_POSITIVE

        raw_timestamps.append(raw_ts.strip())
        candles.append(
            IndexCandleRecord(
                timestamp=parsed_ts,
                open=open_price,
                high=high_price,
                low=low_price,
                close=close_price,
                volume=volume_val,
                open_interest=oi_val,
                volume_availability=vol_avail,
                oi_availability=oi_avail,
            )
        )

    return tuple(candles), tuple(raw_timestamps)
