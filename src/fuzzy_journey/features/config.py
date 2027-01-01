"""Immutable configuration and controlled version provenance for Phase 3 features."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass

# Controlled code-level provenance constants (never caller-settable on FeatureConfig).
FEATURE_SCHEMA_VERSION = "1.3"
FEATURE_ENGINE_VERSION = "1.3"
CONFIG_HASH_VERSION = "1.1"
BURN_IN_POLICY_VERSION = "1.1"
SERIES_DIGEST_VERSION = "1.0"

# Multiplier rationale for default minimum recursive burn-in:
# - For EMA(P) with alpha = 2/(P+1), at 5*P total bars (4*P bars past the SMA seed),
#   remaining seed weight is ((P-1)/(P+1))^(4*P) <= 0.034% for P=50.
# - For Wilder RSI/ATR with alpha = 1/P, at 5*P updates past seed/first bar,
#   remaining seed weight is ((P-1)/P)^(4*P) <= 1.6% for P=14 (and < 1e-7 at 250 bars).
# Sufficient burn-in reduces initialization sensitivity only; it does NOT guarantee
# predictive reliability or statistical validity.
DEFAULT_RECURSIVE_BURN_IN_MULTIPLIER = 5


def _require_positive_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer (got {value!r}).")
    return value


def _require_min_int(value: object, minimum: int, name: str) -> int:
    checked = _require_positive_int(value, name)
    if checked < minimum:
        raise ValueError(f"{name} must be >= {minimum} (got {checked}).")
    return checked


def _copy_positive_int_tuple(value: object, name: str) -> tuple[int, ...]:
    """Defensively copy a sequence of positive integers into an immutable tuple."""
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Sequence):
        raise TypeError(f"{name} must be a tuple or sequence of positive integers.")
    copied = tuple(_require_positive_int(item, f"{name} item") for item in value)
    if not copied:
        raise ValueError(f"{name} must not be empty.")
    return copied


@dataclass(frozen=True)
class FeatureConfig:
    """Immutable lookback periods and burn-in policy for deterministic features.

    Engine, schema, burn-in-policy, and config-hash versions are **code-controlled
    read-only properties** and cannot be overridden via constructor arguments.
    ``config_hash`` fingerprints every behavior-affecting parameter via SHA-256 over
    canonical compact sorted JSON; engine/schema versions are recorded as separate
    provenance fields alongside ``config_hash``.
    """

    ema_periods: tuple[int, ...] = (9, 20, 50)
    rsi_period: int = 14
    atr_period: int = 14
    volume_sma_period: int = 20
    relative_volume_period: int = 20
    return_horizons: tuple[int, ...] = (1, 3, 6)
    realized_volatility_window: int = 20
    volatility_regime_lookback: int = 60
    volatility_regime_low_percentile: int = 25
    volatility_regime_high_percentile: int = 75
    ema_alignment_periods: tuple[int, int, int] = (9, 20, 50)
    ema_spread_periods: tuple[int, int] = (9, 20)
    min_burn_in_bars: int | None = None
    same_slot_volume_lookback: int = 20
    same_slot_volume_min_sessions: int = 10

    def __post_init__(self) -> None:
        ema_checked = _copy_positive_int_tuple(self.ema_periods, "ema_periods")
        if len(set(ema_checked)) != len(ema_checked):
            raise ValueError(f"ema_periods must not contain duplicates (got {ema_checked!r}).")
        if ema_checked != tuple(sorted(ema_checked)):
            raise ValueError(
                f"ema_periods must be sorted strictly ascending (got {ema_checked!r})."
            )

        _require_positive_int(self.rsi_period, "rsi_period")
        _require_positive_int(self.atr_period, "atr_period")
        _require_positive_int(self.volume_sma_period, "volume_sma_period")
        _require_positive_int(self.relative_volume_period, "relative_volume_period")
        _require_positive_int(self.same_slot_volume_lookback, "same_slot_volume_lookback")
        _require_positive_int(self.same_slot_volume_min_sessions, "same_slot_volume_min_sessions")
        if self.same_slot_volume_min_sessions > self.same_slot_volume_lookback:
            raise ValueError(
                "same_slot_volume_min_sessions cannot exceed same_slot_volume_lookback."
            )

        horizons_checked = _copy_positive_int_tuple(self.return_horizons, "return_horizons")
        if len(set(horizons_checked)) != len(horizons_checked):
            raise ValueError(
                f"return_horizons must not contain duplicates (got {horizons_checked!r})."
            )
        if horizons_checked != tuple(sorted(horizons_checked)):
            raise ValueError(
                f"return_horizons must be sorted strictly ascending (got {horizons_checked!r})."
            )

        # Sample standard deviation (ddof=1) requires at least 2 observations.
        _require_min_int(self.realized_volatility_window, 2, "realized_volatility_window")
        _require_positive_int(self.volatility_regime_lookback, "volatility_regime_lookback")

        low_pct = _require_positive_int(
            self.volatility_regime_low_percentile, "volatility_regime_low_percentile"
        )
        high_pct = _require_positive_int(
            self.volatility_regime_high_percentile, "volatility_regime_high_percentile"
        )
        if not (1 <= low_pct < high_pct <= 99):
            raise ValueError(
                "volatility regime percentiles must satisfy 1 <= low < high <= 99 "
                f"(got low={low_pct}, high={high_pct})."
            )

        align_checked = _copy_positive_int_tuple(
            self.ema_alignment_periods, "ema_alignment_periods"
        )
        if len(align_checked) != 3:
            raise ValueError("ema_alignment_periods must contain exactly 3 periods.")
        if not (align_checked[0] < align_checked[1] < align_checked[2]):
            raise ValueError(
                f"ema_alignment_periods must be strictly ascending (got {align_checked!r})."
            )
        missing_align = set(align_checked) - set(ema_checked)
        if missing_align:
            raise ValueError(
                f"ema_alignment_periods {align_checked!r} must all appear in "
                f"ema_periods {ema_checked!r} (missing {sorted(missing_align)})."
            )

        spread_checked = _copy_positive_int_tuple(self.ema_spread_periods, "ema_spread_periods")
        if len(spread_checked) != 2:
            raise ValueError("ema_spread_periods must contain exactly 2 periods.")
        if spread_checked[0] >= spread_checked[1]:
            raise ValueError(
                f"ema_spread_periods must be (fast, slow) with fast < slow "
                f"(got {spread_checked!r})."
            )
        missing_spread = set(spread_checked) - set(ema_checked)
        if missing_spread:
            raise ValueError(
                f"ema_spread_periods {spread_checked!r} must all appear in "
                f"ema_periods {ema_checked!r} (missing {sorted(missing_spread)})."
            )

        if self.min_burn_in_bars is not None:
            _require_positive_int(self.min_burn_in_bars, "min_burn_in_bars")

        object.__setattr__(self, "ema_periods", ema_checked)
        object.__setattr__(self, "return_horizons", horizons_checked)
        object.__setattr__(self, "ema_alignment_periods", align_checked)
        object.__setattr__(self, "ema_spread_periods", spread_checked)

    @property
    def feature_schema_version(self) -> str:
        """Controlled code-level feature output schema version."""
        return FEATURE_SCHEMA_VERSION

    @property
    def feature_engine_version(self) -> str:
        """Controlled code-level feature engine implementation version."""
        return FEATURE_ENGINE_VERSION

    @property
    def burn_in_policy_version(self) -> str:
        """Controlled code-level minimum burn-in policy version."""
        return BURN_IN_POLICY_VERSION

    @property
    def config_hash_version(self) -> str:
        """Controlled canonical config-hash format version."""
        return CONFIG_HASH_VERSION

    @property
    def effective_min_burn_in_bars(self) -> int:
        """Minimum history length required before series status becomes ``READY``.

        Distinct from individual indicator first non-null warm-up bars.
        Defaults to ``250`` bars for the standard configuration (driven by
        ``5 * max(ema_periods)`` = ``5 * 50``).
        """
        m = DEFAULT_RECURSIVE_BURN_IN_MULTIPLIER
        indicator_floor = max(
            m * max(self.ema_periods),
            m * self.rsi_period + 1,
            m * self.atr_period,
            self.volume_sma_period,
            self.relative_volume_period + 1,
            max(self.return_horizons) + 1,
            self.realized_volatility_window + 1 + self.volatility_regime_lookback,
        )
        if self.min_burn_in_bars is not None:
            return max(self.min_burn_in_bars, indicator_floor)
        return indicator_floor

    def canonical_parameters(self) -> dict[str, object]:
        """Return every behavior-affecting parameter for deterministic config hashing."""
        return {
            "atr_period": self.atr_period,
            "config_hash_version": CONFIG_HASH_VERSION,
            "ema_alignment_periods": list(self.ema_alignment_periods),
            "ema_periods": list(self.ema_periods),
            "ema_spread_periods": list(self.ema_spread_periods),
            "min_burn_in_bars": self.effective_min_burn_in_bars,
            "realized_volatility_window": self.realized_volatility_window,
            "relative_volume_period": self.relative_volume_period,
            "same_slot_volume_lookback": self.same_slot_volume_lookback,
            "same_slot_volume_min_sessions": self.same_slot_volume_min_sessions,
            "return_horizons": list(self.return_horizons),
            "rsi_period": self.rsi_period,
            "volatility_regime_high_percentile": self.volatility_regime_high_percentile,
            "volatility_regime_lookback": self.volatility_regime_lookback,
            "volatility_regime_low_percentile": self.volatility_regime_low_percentile,
            "volume_sma_period": self.volume_sma_period,
        }

    @property
    def config_hash(self) -> str:
        """SHA-256 hex digest of canonical compact sorted JSON of behavior-affecting params."""
        payload = json.dumps(
            self.canonical_parameters(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, object]:
        """Serialize configuration and controlled provenance to a deterministic dict."""
        result = self.canonical_parameters()
        result["burn_in_policy_version"] = self.burn_in_policy_version
        result["config_hash"] = self.config_hash
        result["feature_engine_version"] = self.feature_engine_version
        result["feature_schema_version"] = self.feature_schema_version
        return result
