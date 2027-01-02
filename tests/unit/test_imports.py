"""Verify package modules import cleanly and Phase 5+ modules remain placeholders."""

from __future__ import annotations

import importlib

import pytest

import fuzzy_journey

PACKAGE_MODULES = (
    "fuzzy_journey",
    "fuzzy_journey.config",
    "fuzzy_journey.data",
    "fuzzy_journey.data.models",
    "fuzzy_journey.data.instruments",
    "fuzzy_journey.data.providers",
    "fuzzy_journey.data.validation",
    "fuzzy_journey.data.validation.calendar",
    "fuzzy_journey.data.validation.completeness",
    "fuzzy_journey.data.ingestion",
    "fuzzy_journey.data.ingestion.backfill",
    "fuzzy_journey.data.corporate_actions",
    "fuzzy_journey.data.corporate_actions.models",
    "fuzzy_journey.data.corporate_actions.adjustments",
    "fuzzy_journey.features",
    "fuzzy_journey.features.config",
    "fuzzy_journey.features.models",
    "fuzzy_journey.features.session",
    "fuzzy_journey.features.engine",
    "fuzzy_journey.features.indicators",
    "fuzzy_journey.features.indicators.ema",
    "fuzzy_journey.features.indicators.rsi",
    "fuzzy_journey.features.indicators.atr",
    "fuzzy_journey.features.indicators.vwap",
    "fuzzy_journey.features.indicators.volume",
    "fuzzy_journey.features.indicators.returns",
    "fuzzy_journey.features.indicators.volatility",
    "fuzzy_journey.signals",
    "fuzzy_journey.signals.config",
    "fuzzy_journey.signals.models",
    "fuzzy_journey.signals.firewall",
    "fuzzy_journey.signals.engine",
    "fuzzy_journey.signals.store",
    "fuzzy_journey.backtest",
    "fuzzy_journey.evaluation",
    "fuzzy_journey.human_review",
    "fuzzy_journey.reporting",
)

PLACEHOLDER_MODULES = (
    "fuzzy_journey.backtest",
    "fuzzy_journey.evaluation",
    "fuzzy_journey.human_review",
    "fuzzy_journey.reporting",
)


@pytest.mark.unit
@pytest.mark.parametrize("module_name", PACKAGE_MODULES)
def test_module_imports(module_name: str) -> None:
    module = importlib.import_module(module_name)
    assert module.__name__ == module_name
    assert module.__doc__ is not None and module.__doc__.strip()


@pytest.mark.unit
@pytest.mark.parametrize("module_name", PLACEHOLDER_MODULES)
def test_placeholder_modules_state_phase_0_status(module_name: str) -> None:
    module = importlib.import_module(module_name)
    assert module.__doc__ is not None
    assert "Not implemented in Phase 0" in module.__doc__


@pytest.mark.unit
def test_package_metadata() -> None:
    assert fuzzy_journey.__version__ == "0.1.0"
    assert fuzzy_journey.PHASE == "phase-3-technical-feature-engine"
