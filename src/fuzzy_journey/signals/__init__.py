"""Phase 4 deterministic rule-based signal engine and explanations (no ML, no execution)."""

from fuzzy_journey.signals.config import (
    DEFAULT_ALLOWED_PRICE_BASES,
    FIREWALL_POLICY_VERSION,
    SIGNAL_CONFIG_HASH_VERSION,
    SIGNAL_ENGINE_VERSION,
    SIGNAL_SCHEMA_VERSION,
    SignalRuleConfig,
    default_draft_rule_config,
)
from fuzzy_journey.signals.engine import SignalEngine, evaluate_signal_batch
from fuzzy_journey.signals.firewall import FirewallResult, evaluate_data_quality_firewall
from fuzzy_journey.signals.models import (
    SIGNAL_DISCLAIMER,
    ConfidenceAssessment,
    DataQualityContext,
    InvalidationCondition,
    SignalAction,
    SignalBatchResult,
    SignalBatchSummary,
    SignalExplanation,
    SignalInputError,
    SignalLifecycleState,
    SignalRecord,
    compute_replay_digest,
)

__all__ = [
    "DEFAULT_ALLOWED_PRICE_BASES",
    "FIREWALL_POLICY_VERSION",
    "SIGNAL_CONFIG_HASH_VERSION",
    "SIGNAL_DISCLAIMER",
    "SIGNAL_ENGINE_VERSION",
    "SIGNAL_SCHEMA_VERSION",
    "ConfidenceAssessment",
    "DataQualityContext",
    "FirewallResult",
    "InvalidationCondition",
    "SignalAction",
    "SignalBatchResult",
    "SignalBatchSummary",
    "SignalEngine",
    "SignalExplanation",
    "SignalInputError",
    "SignalLifecycleState",
    "SignalRecord",
    "SignalRuleConfig",
    "compute_replay_digest",
    "default_draft_rule_config",
    "evaluate_data_quality_firewall",
    "evaluate_signal_batch",
]
