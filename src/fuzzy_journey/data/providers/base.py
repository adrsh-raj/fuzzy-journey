"""Provider interface and safe exception hierarchy for market-data adapters."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import Protocol

from fuzzy_journey.data.models import (
    HistoricalFetchResult,
    InstrumentFetchResult,
    InstrumentRecord,
    ProviderMetadata,
)


class ProviderError(RuntimeError):
    """Base error for provider failures (messages must never include credentials)."""


class AuthenticationError(ProviderError):
    """Raised when credentials are missing or rejected (HTTP 401)."""


class PermissionDeniedError(ProviderError):
    """Raised when provider denies access or entitlement (HTTP 403)."""


class RateLimitError(ProviderError):
    """Raised when provider rate limits remain exhausted or Retry-After exceeds wait ceiling."""


class TransientProviderError(ProviderError):
    """Raised on transient transport failures or 5xx responses after bounded retries."""


class ProviderContractError(ProviderError):
    """Raised on invalid request parameters, non-retryable 4xx, or malformed payloads."""


class MarketDataProvider(Protocol):
    """Read-only market-data provider contract for Phase 1."""

    def get_instruments(self) -> InstrumentFetchResult:
        """Fetch and parse the provider's NSE cash-equity instrument master."""
        ...

    def resolve_instrument(
        self,
        symbol: str,
        instruments: Sequence[InstrumentRecord] | None = None,
    ) -> InstrumentRecord:
        """Resolve a trading symbol to a unique NSE cash-equity instrument record."""
        ...

    def get_historical_candles(
        self,
        *,
        instrument_key: str,
        interval: str,
        from_date: date,
        to_date: date,
        instruments: Sequence[InstrumentRecord] | None = None,
    ) -> HistoricalFetchResult:
        """Fetch historical OHLCV candles for one verified NSE_EQ/EQ/NSE instrument."""
        ...

    def get_provider_metadata(self) -> ProviderMetadata:
        """Return non-secret metadata describing the provider contract."""
        ...
