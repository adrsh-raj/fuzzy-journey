"""Market-data provider protocol, safe exceptions, and Upstox adapter."""

from fuzzy_journey.data.providers.base import (
    AuthenticationError,
    MarketDataProvider,
    PermissionDeniedError,
    ProviderContractError,
    ProviderError,
    RateLimitError,
    TransientProviderError,
)
from fuzzy_journey.data.providers.upstox import (
    UPSTOX_API_VERSION,
    UPSTOX_HISTORICAL_ENDPOINT_TEMPLATE,
    UPSTOX_PROVIDER_NAME,
    UpstoxProvider,
    parse_historical_response,
    validate_historical_request,
)

__all__ = [
    "UPSTOX_API_VERSION",
    "UPSTOX_HISTORICAL_ENDPOINT_TEMPLATE",
    "UPSTOX_PROVIDER_NAME",
    "AuthenticationError",
    "MarketDataProvider",
    "PermissionDeniedError",
    "ProviderContractError",
    "ProviderError",
    "RateLimitError",
    "TransientProviderError",
    "UpstoxProvider",
    "parse_historical_response",
    "validate_historical_request",
]
