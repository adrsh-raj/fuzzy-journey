"""Canonical Phase 2 data models and row-level normalization pipeline."""

from fuzzy_journey.data.canonical.models import (
    CANONICAL_SCHEMA_VERSION,
    DEFAULT_NORMALIZATION_VERSION,
    DEFAULT_OUTLIER_MAX_BAR_RANGE_PCT,
    CanonicalCandle,
    IngestionRunSummary,
    NormalizationBatch,
    QuarantineRecord,
    RowOutcome,
    SourceManifestRef,
)
from fuzzy_journey.data.canonical.normalizer import (
    CanonicalPipelineError,
    RawArtifactVerificationError,
    load_phase1_manifest,
    normalize_raw_artifact,
    resolve_and_verify_raw_artifact,
)

__all__ = [
    "CANONICAL_SCHEMA_VERSION",
    "DEFAULT_NORMALIZATION_VERSION",
    "DEFAULT_OUTLIER_MAX_BAR_RANGE_PCT",
    "CanonicalCandle",
    "CanonicalPipelineError",
    "IngestionRunSummary",
    "NormalizationBatch",
    "QuarantineRecord",
    "RawArtifactVerificationError",
    "RowOutcome",
    "SourceManifestRef",
    "load_phase1_manifest",
    "normalize_raw_artifact",
    "resolve_and_verify_raw_artifact",
]
