"""Phase 3 deterministic, strictly causal technical feature engine.

Pure-Python implementation with zero heavy runtime dependencies and zero database
coupling. Accepts Phase 2 :class:`CanonicalCandle` records and outputs immutable,
versioned :class:`FeatureRecord` objects. Descriptive indicators only — no trading
signals, strategy rules, or backtesting logic live in this package.
"""

from fuzzy_journey.features.config import (
    FEATURE_ENGINE_VERSION,
    FEATURE_SCHEMA_VERSION,
    FeatureConfig,
)
from fuzzy_journey.features.engine import (
    FeatureEngine,
    compute_feature_batch,
    compute_features,
)
from fuzzy_journey.features.models import (
    CORPORATE_ACTION_WARNING,
    INTRADAY_GAP_WARNING,
    SESSION_VWAP_PROXY_WARNING,
    FeatureBatchResult,
    FeatureBatchSummary,
    FeatureInputError,
    FeatureRecord,
    IntradayGap,
)

__all__ = [
    "CORPORATE_ACTION_WARNING",
    "FEATURE_ENGINE_VERSION",
    "FEATURE_SCHEMA_VERSION",
    "INTRADAY_GAP_WARNING",
    "SESSION_VWAP_PROXY_WARNING",
    "FeatureBatchResult",
    "FeatureBatchSummary",
    "FeatureConfig",
    "FeatureEngine",
    "FeatureInputError",
    "FeatureRecord",
    "IntradayGap",
    "compute_feature_batch",
    "compute_features",
]
