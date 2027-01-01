"""Phase 3.1 deterministic, strictly causal, atomic technical feature engine.

Pure-Python implementation with zero heavy runtime dependencies and zero database
coupling. Accepts Phase 2 :class:`CanonicalCandle` records and outputs immutable,
versioned :class:`FeatureRecord` objects with series lineage, burn-in readiness,
5-minute grid & versioned session validation, expected-slot completeness, controlled
version provenance / config hashing, and atomic incremental stepping.
"""

from fuzzy_journey.features.config import (
    BURN_IN_POLICY_VERSION,
    CONFIG_HASH_VERSION,
    FEATURE_ENGINE_VERSION,
    FEATURE_SCHEMA_VERSION,
    SERIES_DIGEST_VERSION,
    FeatureConfig,
)
from fuzzy_journey.features.engine import (
    FeatureEngine,
    compute_feature_batch,
    compute_features,
)
from fuzzy_journey.features.models import (
    CALENDAR_NOT_ASSESSED_WARNING,
    COMPLETENESS_BOUNDARY_WARNING,
    CORPORATE_ACTION_WARNING,
    INTRADAY_GAP_WARNING,
    MISSING_SESSION_WARNING,
    SERIES_BURN_IN_INCOMPLETE_WARNING,
    SESSION_VWAP_PROXY_PARTIAL_WARNING,
    SESSION_VWAP_PROXY_WARNING,
    FeatureBatchResult,
    FeatureBatchSummary,
    FeatureInputError,
    FeatureRecord,
    IntradayGap,
    SessionCompleteness,
    SessionCompletenessReport,
)
from fuzzy_journey.features.session import SessionContext

__all__ = [
    "BURN_IN_POLICY_VERSION",
    "CALENDAR_NOT_ASSESSED_WARNING",
    "COMPLETENESS_BOUNDARY_WARNING",
    "CONFIG_HASH_VERSION",
    "CORPORATE_ACTION_WARNING",
    "FEATURE_ENGINE_VERSION",
    "FEATURE_SCHEMA_VERSION",
    "INTRADAY_GAP_WARNING",
    "MISSING_SESSION_WARNING",
    "SERIES_BURN_IN_INCOMPLETE_WARNING",
    "SERIES_DIGEST_VERSION",
    "SESSION_VWAP_PROXY_PARTIAL_WARNING",
    "SESSION_VWAP_PROXY_WARNING",
    "FeatureBatchResult",
    "FeatureBatchSummary",
    "FeatureConfig",
    "FeatureEngine",
    "FeatureInputError",
    "FeatureRecord",
    "IntradayGap",
    "SessionCompleteness",
    "SessionCompletenessReport",
    "SessionContext",
    "compute_feature_batch",
    "compute_features",
]
