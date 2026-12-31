"""Unit tests for Phase 0 configuration loading, validation, and redaction."""

from __future__ import annotations

import io
import logging
import os
from pathlib import Path

import pytest

from fuzzy_journey.config import (
    ConfigurationError,
    Environment,
    SecretRedactingFilter,
    SecretValue,
    discover_credential_env_vars,
    load_config,
    load_env_file,
    redact_secrets,
)


@pytest.mark.unit
def test_load_config_minimal_required_defaults() -> None:
    config = load_config(
        environ={
            "FUZZY_JOURNEY_ENV": "research",
            "FUZZY_JOURNEY_DATA_DIR": "./local-data",
        }
    )

    assert config.env is Environment.RESEARCH
    assert config.data_dir == Path("./local-data")
    assert config.reports_dir == Path("./reports")
    assert config.log_level == "INFO"
    assert config.timezone == "Asia/Kolkata"
    assert config.bar_interval == "5m"
    assert config.live_trading_enabled is False
    assert config.market_data_api_key is None
    assert config.market_data_api_secret is None
    assert config.database_url is None


@pytest.mark.unit
def test_load_config_reports_all_missing_required_vars() -> None:
    with pytest.raises(ConfigurationError) as exc_info:
        load_config(environ={})

    message = str(exc_info.value)
    assert "FUZZY_JOURNEY_ENV" in message
    assert "FUZZY_JOURNEY_DATA_DIR" in message


@pytest.mark.unit
@pytest.mark.parametrize("bad_env", ["live", "production", "staging", "invalid"])
def test_load_config_rejects_disallowed_environment(bad_env: str) -> None:
    with pytest.raises(ConfigurationError, match="FUZZY_JOURNEY_ENV"):
        load_config(
            environ={
                "FUZZY_JOURNEY_ENV": bad_env,
                "FUZZY_JOURNEY_DATA_DIR": "./data",
            }
        )


@pytest.mark.unit
def test_load_config_rejects_live_trading_enabled() -> None:
    with pytest.raises(ConfigurationError, match="live execution is prohibited"):
        load_config(
            environ={
                "FUZZY_JOURNEY_ENV": "paper",
                "FUZZY_JOURNEY_DATA_DIR": "./data",
                "FUZZY_JOURNEY_LIVE_TRADING_ENABLED": "true",
            }
        )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("var_name", "bad_value"),
    [
        ("FUZZY_JOURNEY_LOG_LEVEL", "VERBOSE"),
        ("FUZZY_JOURNEY_TIMEZONE", "Mars/Olympus_Mons"),
        ("FUZZY_JOURNEY_BAR_INTERVAL", "1m"),
        ("FUZZY_JOURNEY_REPORTS_DIR", "   "),
        ("FUZZY_JOURNEY_LIVE_TRADING_ENABLED", "maybe"),
    ],
)
def test_load_config_rejects_invalid_optional_values(var_name: str, bad_value: str) -> None:
    env = {
        "FUZZY_JOURNEY_ENV": "test",
        "FUZZY_JOURNEY_DATA_DIR": "./data",
        var_name: bad_value,
    }
    with pytest.raises(ConfigurationError, match=var_name):
        load_config(environ=env)


@pytest.mark.unit
def test_secrets_are_redacted_across_repr_str_summary_and_equality() -> None:
    api_key = "demo-api-key-12345"
    api_secret = "demo-api-secret-67890"
    db_url = "postgresql://user:super-secret-pass@localhost:5432/fuzzy"

    config = load_config(
        environ={
            "FUZZY_JOURNEY_ENV": "development",
            "FUZZY_JOURNEY_DATA_DIR": "./data",
            "FUZZY_JOURNEY_MARKET_DATA_API_KEY": api_key,
            "FUZZY_JOURNEY_MARKET_DATA_API_SECRET": api_secret,
            "FUZZY_JOURNEY_DATABASE_URL": db_url,
        }
    )

    assert config.market_data_api_key == SecretValue(api_key)
    assert config.market_data_api_key != SecretValue("other-key")
    assert (config.market_data_api_key == api_key) is False

    rendered = f"{config!r} {config!s} {config.safe_summary()}"
    for secret in (api_key, api_secret, db_url, "super-secret-pass"):
        assert secret not in rendered

    summary = config.safe_summary()
    assert summary["market_data_api_key_configured"] is True
    assert summary["market_data_api_secret_configured"] is True
    assert summary["database_url_configured"] is True


@pytest.mark.unit
def test_blank_optional_secrets_map_to_none() -> None:
    config = load_config(
        environ={
            "FUZZY_JOURNEY_ENV": "development",
            "FUZZY_JOURNEY_DATA_DIR": "./data",
            "FUZZY_JOURNEY_MARKET_DATA_API_KEY": "   ",
            "FUZZY_JOURNEY_MARKET_DATA_API_SECRET": "",
            "FUZZY_JOURNEY_DATABASE_URL": "",
        }
    )

    assert config.secret_values() == ()
    assert config.safe_summary()["database_url_configured"] is False


@pytest.mark.unit
def test_redact_secrets_masks_longest_first() -> None:
    text = "token=abc123456 short=abc"
    result = redact_secrets(text, [SecretValue("abc"), SecretValue("abc123456"), None, ""])
    assert result == "token=<REDACTED> short=<REDACTED>"


@pytest.mark.unit
def test_secret_redacting_filter_masks_formatted_log_records() -> None:
    secret = SecretValue("top-secret-token-xyz")
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(SecretRedactingFilter([secret]))
    logger = logging.getLogger("fuzzy_journey.tests.redaction")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.handlers.clear()
    logger.addHandler(handler)
    try:
        logger.info("Using credential=%s", secret.get_secret_value())
    finally:
        logger.removeHandler(handler)

    output = stream.getvalue()
    assert "top-secret-token-xyz" not in output
    assert "<REDACTED>" in output


@pytest.mark.unit
def test_load_env_file_parses_supported_syntax_and_precedence(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "# Comment line",
                "",
                "FUZZY_JOURNEY_ENV=development",
                'FUZZY_JOURNEY_DATA_DIR="./env-data"',
                "FUZZY_JOURNEY_LOG_LEVEL='DEBUG'",
                "FUZZY_JOURNEY_DATABASE_URL=scheme://user:p#ss@host/db",
                "FUZZY_JOURNEY_MARKET_DATA_API_KEY=",
            ]
        ),
        encoding="utf-8",
    )

    parsed = load_env_file(env_file)
    assert parsed["FUZZY_JOURNEY_DATABASE_URL"] == "scheme://user:p#ss@host/db"

    snapshot = dict(os.environ)
    config = load_config(
        environ={"FUZZY_JOURNEY_LOG_LEVEL": "WARNING"},
        env_file=env_file,
    )
    assert dict(os.environ) == snapshot
    assert config.env is Environment.DEVELOPMENT
    assert config.data_dir == Path("./env-data")
    assert config.log_level == "WARNING"
    assert config.market_data_api_key is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "content",
    [
        "NOT_AN_ASSIGNMENT_WITH_SECRET_VALUE",
        "bad-key=some-secret",
        "FUZZY_JOURNEY_ENV='unterminated",
        "FUZZY_JOURNEY_ENV=development\nFUZZY_JOURNEY_ENV=test",
    ],
)
def test_load_env_file_rejects_malformed_input_without_leaking_values(
    tmp_path: Path, content: str
) -> None:
    env_file = tmp_path / "bad.env"
    env_file.write_text(content, encoding="utf-8")

    with pytest.raises(ConfigurationError) as exc_info:
        load_env_file(env_file)

    message = str(exc_info.value)
    assert "SECRET_VALUE" not in message
    assert "some-secret" not in message
    assert "unterminated" not in message


@pytest.mark.unit
def test_load_env_file_missing_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="not found"):
        load_env_file(tmp_path / "missing.env")


@pytest.mark.unit
def test_secret_value_is_immutable() -> None:
    secret = SecretValue("immutable-demo-secret")

    with pytest.raises(AttributeError, match="immutable"):
        secret._value = "changed-secret"

    with pytest.raises(AttributeError, match="immutable"):
        delattr(secret, "_value")

    assert secret.get_secret_value() == "immutable-demo-secret"


@pytest.mark.unit
def test_upstox_access_token_precedence_and_no_api_key_aliasing() -> None:
    # API key and secret must NOT be treated as an OAuth access token.
    without_token = load_config(
        environ={
            "FUZZY_JOURNEY_ENV": "research",
            "FUZZY_JOURNEY_DATA_DIR": "./data",
            "FUZZY_JOURNEY_MARKET_DATA_API_KEY": "api-key-only",
            "FUZZY_JOURNEY_MARKET_DATA_API_SECRET": "api-secret-only",
        }
    )
    assert without_token.upstox_access_token is None
    assert without_token.safe_summary()["upstox_access_token_configured"] is False

    # UPSTOX_ACCESS_TOKEN fallback works when namespaced var is absent.
    fallback = load_config(
        environ={
            "FUZZY_JOURNEY_ENV": "research",
            "FUZZY_JOURNEY_DATA_DIR": "./data",
            "UPSTOX_ACCESS_TOKEN": "fallback-token",
        }
    )
    assert fallback.upstox_access_token == SecretValue("fallback-token")
    assert "fallback-token" not in f"{fallback!r} {fallback.safe_summary()}"
    assert fallback.safe_summary()["upstox_access_token_configured"] is True

    # FUZZY_JOURNEY_UPSTOX_ACCESS_TOKEN takes precedence over UPSTOX_ACCESS_TOKEN.
    preferred = load_config(
        environ={
            "FUZZY_JOURNEY_ENV": "research",
            "FUZZY_JOURNEY_DATA_DIR": "./data",
            "UPSTOX_ACCESS_TOKEN": "fallback-token",
            "FUZZY_JOURNEY_UPSTOX_ACCESS_TOKEN": "preferred-token",
        }
    )
    assert preferred.upstox_access_token == SecretValue("preferred-token")
    assert SecretValue("preferred-token") in preferred.secret_values()


@pytest.mark.unit
def test_discover_credential_env_vars_returns_names_and_bools_only() -> None:
    found = discover_credential_env_vars(
        environ={
            "UPSTOX_ACCESS_TOKEN": "super-secret-value",
            "FUZZY_JOURNEY_ENV": "research",
            "MARKET_DATA_EMPTY": "   ",
            "UNRELATED_VAR": "ignored",
        }
    )
    assert found == {
        "FUZZY_JOURNEY_ENV": True,
        "MARKET_DATA_EMPTY": False,
        "UPSTOX_ACCESS_TOKEN": True,
    }
    assert "super-secret-value" not in str(found)


@pytest.mark.unit
@pytest.mark.parametrize(
    "var_name",
    ["FUZZY_JOURNEY_UPSTOX_BASE_URL", "FUZZY_JOURNEY_UPSTOX_INSTRUMENTS_URL"],
)
def test_upstox_urls_require_https(var_name: str) -> None:
    with pytest.raises(ConfigurationError, match=var_name):
        load_config(
            environ={
                "FUZZY_JOURNEY_ENV": "research",
                "FUZZY_JOURNEY_DATA_DIR": "./data",
                var_name: "http://api.upstox.com",
            }
        )
