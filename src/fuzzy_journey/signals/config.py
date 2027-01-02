"""Immutable, versioned configuration for Phase 4 rule-based signal engine.

Default rule configurations are explicitly ``DRAFT_UNAPPROVED`` and ``enabled=False``
so no unapproved strategy thresholds are ever treated as active trading rules.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

SIGNAL_SCHEMA_VERSION = "1.0"
SIGNAL_ENGINE_VERSION = "1.0"
SIGNAL_CONFIG_HASH_VERSION = "1.0"
FIREWALL_POLICY_VERSION = "1.0"

RuleApprovalStatus = Literal["DRAFT_UNAPPROVED", "APPROVED_FOR_RESEARCH"]
DEFAULT_ALLOWED_PRICE_BASES: tuple[str, ...] = (
    "PROVIDER_ADJUSTED",
    "SPLIT_BONUS_ADJUSTED",
    "TOTAL_RETURN",
)


def _require_non_empty_str(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or value.strip() != value:
        raise ValueError(f"{name} must be a non-empty string without surrounding whitespace.")
    return value


def _require_bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be an actual bool (got {type(value).__name__}).")
    return value


def _require_positive_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer (got {value!r}).")
    return value


def _require_optional_finite_float(value: object, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a float or None (got {type(value).__name__}).")
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"{name} must be finite (got {value!r}).")
    return parsed


def _copy_str_tuple(value: object, name: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Sequence):
        raise TypeError(f"{name} must be a non-string sequence of strings.")
    items = tuple(_require_non_empty_str(item, f"{name} item") for item in value)
    if not items:
        raise ValueError(f"{name} must not be empty.")
    return items


@dataclass(frozen=True)
class SignalRuleConfig:
    """Immutable rule specification and mandatory data-quality firewall policy.

    All code-level provenance versions are read-only properties backed by module
    constants and cannot be overridden via constructor arguments.

    By default, ``approval_status='DRAFT_UNAPPROVED'``, ``enabled=False``, and all
    predictive thresholds default to ``None`` (no invented trading thresholds).
    """

    rule_id: str = "nse_eq_trend_pullback_draft"
    rule_version: str = "0.1.0-draft"
    approval_status: RuleApprovalStatus = "DRAFT_UNAPPROVED"
    enabled: bool = False
    long_only_cash_mode: bool = True
    allow_sell_setup_informational: bool = True

    # Mandatory firewall policies (fail-closed defaults).
    require_data_truth_pass: bool = True
    require_burn_in_ready: bool = True
    require_calendar_validated: bool = True
    require_complete_session_so_far: bool = True
    require_price_basis_confirmed: bool = True
    allowed_price_bases: tuple[str, ...] = DEFAULT_ALLOWED_PRICE_BASES
    require_cas_assessed_when_post_cas: bool = True
    require_index_membership: bool = True
    require_provenance_verified: bool = True
    block_on_preceding_intraday_gap: bool = True
    block_on_vwap_opening_gap: bool = True
    max_data_staleness_seconds: int = 360

    # Setup expiry & optional rule thresholds (None by default — unapproved until explicitly set).
    expiry_bars: int = 3
    require_ema_alignment: bool = True
    require_price_vs_vwap_proxy: bool = True
    rsi_long_min: float | None = None
    rsi_long_max: float | None = None
    rsi_short_min: float | None = None
    rsi_short_max: float | None = None
    min_abs_atr_norm_ema_spread: float | None = None
    min_relative_volume_same_slot: float | None = None

    def __post_init__(self) -> None:
        _require_non_empty_str(self.rule_id, "rule_id")
        _require_non_empty_str(self.rule_version, "rule_version")
        if self.approval_status not in ("DRAFT_UNAPPROVED", "APPROVED_FOR_RESEARCH"):
            raise ValueError(f"Unsupported approval_status {self.approval_status!r}.")
        for bname in (
            "enabled",
            "long_only_cash_mode",
            "allow_sell_setup_informational",
            "require_data_truth_pass",
            "require_burn_in_ready",
            "require_calendar_validated",
            "require_complete_session_so_far",
            "require_price_basis_confirmed",
            "require_cas_assessed_when_post_cas",
            "require_index_membership",
            "require_provenance_verified",
            "block_on_preceding_intraday_gap",
            "block_on_vwap_opening_gap",
            "require_ema_alignment",
            "require_price_vs_vwap_proxy",
        ):
            _require_bool(getattr(self, bname), bname)
        _require_positive_int(self.max_data_staleness_seconds, "max_data_staleness_seconds")
        _require_positive_int(self.expiry_bars, "expiry_bars")
        copied_bases = tuple(
            sorted(set(_copy_str_tuple(self.allowed_price_bases, "allowed_price_bases")))
        )
        object.__setattr__(self, "allowed_price_bases", copied_bases)

        r_l_min = _require_optional_finite_float(self.rsi_long_min, "rsi_long_min")
        r_l_max = _require_optional_finite_float(self.rsi_long_max, "rsi_long_max")
        r_s_min = _require_optional_finite_float(self.rsi_short_min, "rsi_short_min")
        r_s_max = _require_optional_finite_float(self.rsi_short_max, "rsi_short_max")
        spread = _require_optional_finite_float(
            self.min_abs_atr_norm_ema_spread, "min_abs_atr_norm_ema_spread"
        )
        rvol = _require_optional_finite_float(
            self.min_relative_volume_same_slot, "min_relative_volume_same_slot"
        )
        for name, val in (
            ("rsi_long_min", r_l_min),
            ("rsi_long_max", r_l_max),
            ("rsi_short_min", r_s_min),
            ("rsi_short_max", r_s_max),
        ):
            if val is not None and not (0.0 <= val <= 100.0):
                raise ValueError(f"{name} must lie in [0, 100] (got {val}).")
        if r_l_min is not None and r_l_max is not None and r_l_min > r_l_max:
            raise ValueError("rsi_long_min cannot exceed rsi_long_max.")
        if r_s_min is not None and r_s_max is not None and r_s_min > r_s_max:
            raise ValueError("rsi_short_min cannot exceed rsi_short_max.")
        if spread is not None and spread < 0.0:
            raise ValueError("min_abs_atr_norm_ema_spread must be >= 0.")
        if rvol is not None and rvol <= 0.0:
            raise ValueError("min_relative_volume_same_slot must be > 0.")

        if self.approval_status == "APPROVED_FOR_RESEARCH" and not self.has_complete_thresholds:
            raise ValueError(
                "APPROVED_FOR_RESEARCH config requires all explicit rule thresholds to be set."
            )

    @property
    def signal_schema_version(self) -> str:
        return SIGNAL_SCHEMA_VERSION

    @property
    def signal_engine_version(self) -> str:
        return SIGNAL_ENGINE_VERSION

    @property
    def firewall_policy_version(self) -> str:
        return FIREWALL_POLICY_VERSION

    @property
    def has_complete_thresholds(self) -> bool:
        """Return True iff every directional rule threshold is explicitly configured."""
        return all(
            v is not None
            for v in (
                self.rsi_long_min,
                self.rsi_long_max,
                self.rsi_short_min,
                self.rsi_short_max,
                self.min_abs_atr_norm_ema_spread,
                self.min_relative_volume_same_slot,
            )
        )

    def canonical_parameters(self) -> dict[str, object]:
        """Return every behavior-affecting field for deterministic config hashing."""
        return {
            "allow_sell_setup_informational": self.allow_sell_setup_informational,
            "allowed_price_bases": list(self.allowed_price_bases),
            "approval_status": self.approval_status,
            "block_on_preceding_intraday_gap": self.block_on_preceding_intraday_gap,
            "block_on_vwap_opening_gap": self.block_on_vwap_opening_gap,
            "config_hash_version": SIGNAL_CONFIG_HASH_VERSION,
            "enabled": self.enabled,
            "expiry_bars": self.expiry_bars,
            "firewall_policy_version": FIREWALL_POLICY_VERSION,
            "long_only_cash_mode": self.long_only_cash_mode,
            "max_data_staleness_seconds": self.max_data_staleness_seconds,
            "min_abs_atr_norm_ema_spread": self.min_abs_atr_norm_ema_spread,
            "min_relative_volume_same_slot": self.min_relative_volume_same_slot,
            "require_burn_in_ready": self.require_burn_in_ready,
            "require_calendar_validated": self.require_calendar_validated,
            "require_cas_assessed_when_post_cas": self.require_cas_assessed_when_post_cas,
            "require_complete_session_so_far": self.require_complete_session_so_far,
            "require_data_truth_pass": self.require_data_truth_pass,
            "require_ema_alignment": self.require_ema_alignment,
            "require_index_membership": self.require_index_membership,
            "require_price_basis_confirmed": self.require_price_basis_confirmed,
            "require_price_vs_vwap_proxy": self.require_price_vs_vwap_proxy,
            "require_provenance_verified": self.require_provenance_verified,
            "rsi_long_max": self.rsi_long_max,
            "rsi_long_min": self.rsi_long_min,
            "rsi_short_max": self.rsi_short_max,
            "rsi_short_min": self.rsi_short_min,
            "rule_id": self.rule_id,
            "rule_version": self.rule_version,
        }

    @property
    def config_hash(self) -> str:
        """SHA-256 hex digest over canonical compact sorted JSON parameters."""
        payload = json.dumps(
            self.canonical_parameters(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, object]:
        out = self.canonical_parameters()
        out["config_hash"] = self.config_hash
        out["signal_engine_version"] = self.signal_engine_version
        out["signal_schema_version"] = self.signal_schema_version
        return out


def default_draft_rule_config() -> SignalRuleConfig:
    """Return the disabled, unapproved draft rule configuration."""
    return SignalRuleConfig()
