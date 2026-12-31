"""Integration tests for the Phase 0 repository and package foundation."""

from __future__ import annotations

import io
import logging
import subprocess
import sys
from pathlib import Path

import pytest

from fuzzy_journey.config import Environment, SecretRedactingFilter, load_config

REPO_ROOT = Path(__file__).resolve().parents[2]
ENV_EXAMPLE = REPO_ROOT / ".env.example"

IMPORT_CHECK_SCRIPT = """
import importlib
modules = [
    "fuzzy_journey",
    "fuzzy_journey.config",
    "fuzzy_journey.data",
    "fuzzy_journey.features",
    "fuzzy_journey.signals",
    "fuzzy_journey.backtest",
    "fuzzy_journey.evaluation",
    "fuzzy_journey.human_review",
    "fuzzy_journey.reporting",
]
for name in modules:
    importlib.import_module(name)
print("ok")
"""


@pytest.mark.integration
def test_env_example_loads_cleanly_with_no_live_trading_or_secrets() -> None:
    config = load_config(environ={}, env_file=ENV_EXAMPLE)

    assert config.env is Environment.DEVELOPMENT
    assert config.data_dir == Path("./data")
    assert config.reports_dir == Path("./reports")
    assert config.log_level == "INFO"
    assert config.timezone == "Asia/Kolkata"
    assert config.bar_interval == "5m"
    assert config.live_trading_enabled is False
    assert config.secret_values() == ()


@pytest.mark.integration
def test_installed_package_imports_from_outside_repo_root(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-c", IMPORT_CHECK_SCRIPT],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


@pytest.mark.integration
def test_safe_summary_logging_never_emits_configured_secrets() -> None:
    secret_key = "integration-placeholder-key"
    secret_db = "postgresql://placeholder:integration-secret@localhost/db"
    config = load_config(
        environ={
            "FUZZY_JOURNEY_ENV": "test",
            "FUZZY_JOURNEY_DATA_DIR": "./data",
            "FUZZY_JOURNEY_MARKET_DATA_API_KEY": secret_key,
            "FUZZY_JOURNEY_DATABASE_URL": secret_db,
        }
    )

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(SecretRedactingFilter(config.secret_values()))
    logger = logging.getLogger("fuzzy_journey.tests.integration")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.handlers.clear()
    logger.addHandler(handler)
    try:
        logger.info("config=%s", config.safe_summary())
        logger.info("accidental=%s", secret_key)
    finally:
        logger.removeHandler(handler)

    output = stream.getvalue()
    assert secret_key not in output
    assert secret_db not in output
    assert "'market_data_api_key_configured': True" in output
