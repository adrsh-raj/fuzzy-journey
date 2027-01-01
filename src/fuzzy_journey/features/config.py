"""Immutable configuration for the Phase 3 technical feature engine."""

from __future__ import annotations

from dataclasses import dataclass

FEATURE_SCHEMA_VERSION = "1.0"
FEATURE_ENGINE_VERSION = "1.0"


def _require_positive_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer (got {value!r}).")
    return value


def _require_min_int(value: object, minimum: int, name: str) -> int:
    checked = _require_positive_int(value, name)
    if checked < minimum:
        raise ValueError(f"{name} must be >= {minimum} (got {checked}).")
    return checked


@dataclass(frozen=True)
class FeatureConfig:
    """Configurable lookback periods and version metadata for deterministic features."""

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
    feature_schema_version: str = FEATURE_SCHEMA_VERSION
    feature_engine_version: str = FEATURE_ENGINE_VERSION

    def __post_init__(self) -> None:
        if not self.ema_periods:
            raise ValueError("ema_periods must not be empty.")
        ema_checked = tuple(_require_positive_int(p, "ema_periods item") for p in self.ema_periods)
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

        if not self.return_horizons:
            raise ValueError("return_horizons must not be empty.")
        horizons_checked = tuple(
            _require_positive_int(h, "return_horizons item") for h in self.return_horizons
        )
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

        if len(self.ema_alignment_periods) != 3:
            raise ValueError("ema_alignment_periods must contain exactly 3 periods.")
        align_checked = tuple(
            _require_positive_int(p, "ema_alignment_periods item")
            for p in self.ema_alignment_periods
        )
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

        if len(self.ema_spread_periods) != 2:
            raise ValueError("ema_spread_periods must contain exactly 2 periods.")
        spread_checked = tuple(
            _require_positive_int(p, "ema_spread_periods item") for p in self.ema_spread_periods
        )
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

        if not self.feature_schema_version.strip():
            raise ValueError("feature_schema_version must not be empty.")
        if not self.feature_engine_version.strip():
            raise ValueError("feature_engine_version must not be empty.")

    def to_dict(self) -> dict[str, object]:
        """Serialize configuration to a deterministic JSON-compatible dictionary."""
        return {
            "ema_periods": list(self.ema_periods),
            "rsi_period": self.rsi_period,
            "atr_period": self.atr_period,
            "volume_sma_period": self.volume_sma_period,
            "relative_volume_period": self.relative_volume_period,
            "return_horizons": list(self.return_horizons),
            "realized_volatility_window": self.realized_volatility_window,
            "volatility_regime_lookback": self.volatility_regime_lookback,
            "volatility_regime_low_percentile": self.volatility_regime_low_percentile,
            "volatility_regime_high_percentile": self.volatility_regime_high_percentile,
            "ema_alignment_periods": list(self.ema_alignment_periods),
            "ema_spread_periods": list(self.ema_spread_periods),
            "feature_schema_version": self.feature_schema_version,
            "feature_engine_version": self.feature_engine_version,
        }
