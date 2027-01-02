"""Typed corporate-action models, price-basis enums, and fail-closed adjustments."""

from fuzzy_journey.data.corporate_actions.adjustments import (
    CALCULATION_VERSION,
    derive_adjusted_series,
    write_adjustment_manifest,
)
from fuzzy_journey.data.corporate_actions.models import (
    ADJUSTMENT_MANIFEST_SCHEMA_VERSION,
    ADJUSTMENT_POLICY_VERSION,
    CORPORATE_ACTION_MAPPING_VERSION,
    AdjustedCandle,
    AdjustedSeriesResult,
    AdjustmentFactorEntry,
    AdjustmentManifest,
    AdjustmentPolicyError,
    CorporateActionEvent,
    CorporateActionType,
    EventResolutionStatus,
    PriceBasis,
    resolve_price_basis,
)

__all__ = [
    "ADJUSTMENT_MANIFEST_SCHEMA_VERSION",
    "ADJUSTMENT_POLICY_VERSION",
    "CALCULATION_VERSION",
    "CORPORATE_ACTION_MAPPING_VERSION",
    "AdjustedCandle",
    "AdjustedSeriesResult",
    "AdjustmentFactorEntry",
    "AdjustmentManifest",
    "AdjustmentPolicyError",
    "CorporateActionEvent",
    "CorporateActionType",
    "EventResolutionStatus",
    "PriceBasis",
    "derive_adjusted_series",
    "resolve_price_basis",
    "write_adjustment_manifest",
]
