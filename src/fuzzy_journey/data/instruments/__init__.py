"""NSE cash-equity instrument master parsing, watchlist loading, and resolution."""

from fuzzy_journey.data.instruments.index_master import (
    NSE_INDEX_INSTRUMENT_KEY_PATTERN,
    parse_index_master,
    resolve_index_instrument,
    resolve_index_instrument_by_key,
    validate_nse_index_instrument_key_format,
)
from fuzzy_journey.data.instruments.lifecycle import (
    LIFECYCLE_REGISTRY_SCHEMA_VERSION,
    LifecycleEvidenceError,
    bind_lifecycles_to_cohort,
    load_lifecycle_registry,
)
from fuzzy_journey.data.instruments.master import (
    NSE_EQ_INSTRUMENT_KEY_PATTERN,
    InstrumentResolutionError,
    WatchlistError,
    load_watchlist,
    parse_instrument_master,
    require_verified_tick_size_unit,
    resolve_instrument,
    resolve_instrument_by_key,
    resolve_watchlist,
    validate_nse_eq_instrument_key_format,
)

__all__ = [
    "LIFECYCLE_REGISTRY_SCHEMA_VERSION",
    "NSE_EQ_INSTRUMENT_KEY_PATTERN",
    "NSE_INDEX_INSTRUMENT_KEY_PATTERN",
    "InstrumentResolutionError",
    "LifecycleEvidenceError",
    "WatchlistError",
    "bind_lifecycles_to_cohort",
    "load_lifecycle_registry",
    "load_watchlist",
    "parse_index_master",
    "parse_instrument_master",
    "require_verified_tick_size_unit",
    "resolve_index_instrument",
    "resolve_index_instrument_by_key",
    "resolve_instrument",
    "resolve_instrument_by_key",
    "resolve_watchlist",
    "validate_nse_eq_instrument_key_format",
    "validate_nse_index_instrument_key_format",
]
