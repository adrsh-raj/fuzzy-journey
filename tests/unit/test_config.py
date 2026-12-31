"""Unit tests for configuration loading, URL pinning, tokens, and secret redaction."""

from __future__ import annotations

import io
import logging
import os
from pathlib import Path

import pytest

from fuzzy_journey.config import (
    DEFAULT_UPSTOX_INSTRUMENTS_URL,
    OFFICIAL_UPSTOX_API_ORIGIN,
    ConfigurationError,
    Environment,
    SecretRedactingFilter,
    SecretValue,
    discover_credential_env_vars,
    load_config,
    load_env_file,
    redact_secrets,
    validate_upstox_base_url,
    validate_upstox_instruments_url,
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
    assert config.upstox_base_url == OFFICIAL_UPSTOX_API_ORIGIN
    assert config.upstox_instruments_url == DEFAULT_UPSTOX_INSTRUMENTS_URL
    assert config.upstox_access_token is None
    assert config.upstox_token_source is None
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
@pytest.mark.parametrize(
    "bad_url",
    [
        "http://api.upstox.com",
        "https://attacker.example",
        "https://api.upstox.com.attacker.example",
        "https://api.upstox.com@attacker.example",
        "https://user:pass@api.upstox.com",
        "https://api.upstox.com:8443",
        "https://api.upstox.com:443",
        "https://api.upstox.com/v2",
        "https://api.upstox.com?x=1",
        "https://api.upstox.com?",
        "https://api.upstox.com#frag",
        "https://api.upstox.com#",
    ],
)
def test_upstox_base_url_pinning_rejects_untrusted_urls(bad_url: str) -> None:
    with pytest.raises(ValueError):
        validate_upstox_base_url(bad_url)
    with pytest.raises(ConfigurationError, match="FUZZY_JOURNEY_UPSTOX_BASE_URL"):
        load_config(
            environ={
                "FUZZY_JOURNEY_ENV": "research",
                "FUZZY_JOURNEY_DATA_DIR": "./data",
                "FUZZY_JOURNEY_UPSTOX_BASE_URL": bad_url,
            }
        )


@pytest.mark.unit
def test_upstox_official_urls_accepted() -> None:
    assert validate_upstox_base_url("https://api.upstox.com") == OFFICIAL_UPSTOX_API_ORIGIN
    assert validate_upstox_base_url("https://api.upstox.com/") == OFFICIAL_UPSTOX_API_ORIGIN
    assert (
        validate_upstox_instruments_url(DEFAULT_UPSTOX_INSTRUMENTS_URL)
        == DEFAULT_UPSTOX_INSTRUMENTS_URL
    )
    with pytest.raises(ValueError):
        validate_upstox_instruments_url("https://attacker.example/NSE.json.gz")
    with pytest.raises(ValueError):
        validate_upstox_instruments_url(f"{DEFAULT_UPSTOX_INSTRUMENTS_URL}?cache=1")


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
def test_upstox_bearer_token_aliases_precedence_and_conflict_handling() -> None:
    # API key and secret must NOT be treated as Bearer tokens.
    without_token = load_config(
        environ={
            "FUZZY_JOURNEY_ENV": "research",
            "FUZZY_JOURNEY_DATA_DIR": "./data",
            "FUZZY_JOURNEY_MARKET_DATA_API_KEY": "api-key-only",
            "FUZZY_JOURNEY_MARKET_DATA_API_SECRET": "api-secret-only",
        }
    )
    assert without_token.upstox_access_token is None
    assert without_token.upstox_token_source is None
    assert without_token.safe_summary()["upstox_access_token_configured"] is False

    # Analytics token aliases work as read-only Bearer tokens.
    for var_name in (
        "FUZZY_JOURNEY_UPSTOX_ACCESS_TOKEN",
        "UPSTOX_ACCESS_TOKEN",
        "FUZZY_JOURNEY_UPSTOX_ANALYTICS_TOKEN",
        "UPSTOX_ANALYTICS_TOKEN",
    ):
        cfg = load_config(
            environ={
                "FUZZY_JOURNEY_ENV": "research",
                "FUZZY_JOURNEY_DATA_DIR": "./data",
                var_name: "dummy-valid-token",
            }
        )
        assert cfg.upstox_access_token == SecretValue("dummy-valid-token")
        assert cfg.upstox_token_source == var_name
        assert "dummy-valid-token" not in f"{cfg!r} {cfg.safe_summary()}"
        assert cfg.safe_summary()["upstox_access_token_configured"] is True

    # Identical value across two aliases succeeds with deterministic precedence.
    same = load_config(
        environ={
            "FUZZY_JOURNEY_ENV": "research",
            "FUZZY_JOURNEY_DATA_DIR": "./data",
            "UPSTOX_ANALYTICS_TOKEN": "same-token",
            "FUZZY_JOURNEY_UPSTOX_ACCESS_TOKEN": "same-token",
        }
    )
    assert same.upstox_token_source == "FUZZY_JOURNEY_UPSTOX_ACCESS_TOKEN"

    # Conflicting values across aliases fail loudly without leaking token values.
    with pytest.raises(ConfigurationError) as exc_info:
        load_config(
            environ={
                "FUZZY_JOURNEY_ENV": "research",
                "FUZZY_JOURNEY_DATA_DIR": "./data",
                "UPSTOX_ACCESS_TOKEN": "secret-alpha",
                "UPSTOX_ANALYTICS_TOKEN": "secret-beta",
            }
        )
    message = str(exc_info.value)
    assert "UPSTOX_ACCESS_TOKEN" in message
    assert "UPSTOX_ANALYTICS_TOKEN" in message
    assert "secret-alpha" not in message
    assert "secret-beta" not in message


@pytest.mark.unit
def test_discover_credential_env_vars_returns_names_and_bools_only() -> None:
    found = discover_credential_env_vars(
        environ={
            "UPSTOX_ANALYTICS_TOKEN": "super-secret-value",
            "FUZZY_JOURNEY_ENV": "research",
            "MARKET_DATA_EMPTY": "   ",
            "UNRELATED_VAR": "ignored",
        }
    )
    assert found == {
        "FUZZY_JOURNEY_ENV": True,
        "MARKET_DATA_EMPTY": False,
        "UPSTOX_ANALYTICS_TOKEN": True,
    }
    assert "super-secret-value" not in str(found)
