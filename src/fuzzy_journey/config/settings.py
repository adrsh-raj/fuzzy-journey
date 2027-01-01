"""Environment-backed configuration loading and validation.

Supports Phase 0 safety invariants and Phase 1 Upstox read-only configuration.
No network requests, broker logins, or database connections are opened here.
Secret values are wrapped in :class:`SecretValue` so they do not appear in
``repr()``, ``str()``, validation errors, or safe log summaries.
"""

from __future__ import annotations

import hmac
import logging
import os
import re
import traceback
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

REDACTED = "<REDACTED>"

OFFICIAL_UPSTOX_API_ORIGIN = "https://api.upstox.com"
DEFAULT_UPSTOX_BASE_URL = OFFICIAL_UPSTOX_API_ORIGIN
DEFAULT_UPSTOX_INSTRUMENTS_URL = (
    "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"
)
OFFICIAL_UPSTOX_INSTRUMENTS_URLS = frozenset(
    {
        DEFAULT_UPSTOX_INSTRUMENTS_URL,
        "https://assets.upstox.com/market-quote/instruments/exchange/complete.json.gz",
    }
)

_ENV_KEY_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]*$")
_CREDENTIAL_NAME_PATTERN = re.compile(r"(UPSTOX|FUZZY_JOURNEY|MARKET_DATA)", re.IGNORECASE)
_VALID_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})
_VALID_BAR_INTERVALS = frozenset({"5m"})
_TRUE_VALUES = frozenset({"1", "true", "yes"})
_FALSE_VALUES = frozenset({"0", "false", "no"})

_VAR_ENV = "FUZZY_JOURNEY_ENV"
_VAR_DATA_DIR = "FUZZY_JOURNEY_DATA_DIR"
_VAR_REPORTS_DIR = "FUZZY_JOURNEY_REPORTS_DIR"
_VAR_LOG_LEVEL = "FUZZY_JOURNEY_LOG_LEVEL"
_VAR_TIMEZONE = "FUZZY_JOURNEY_TIMEZONE"
_VAR_BAR_INTERVAL = "FUZZY_JOURNEY_BAR_INTERVAL"
_VAR_LIVE_TRADING = "FUZZY_JOURNEY_LIVE_TRADING_ENABLED"
_VAR_UPSTOX_BASE_URL = "FUZZY_JOURNEY_UPSTOX_BASE_URL"
_VAR_UPSTOX_INSTRUMENTS_URL = "FUZZY_JOURNEY_UPSTOX_INSTRUMENTS_URL"
_VAR_MARKET_DATA_API_KEY = "FUZZY_JOURNEY_MARKET_DATA_API_KEY"
_VAR_MARKET_DATA_API_SECRET = "FUZZY_JOURNEY_MARKET_DATA_API_SECRET"  # noqa: S105 - env var name
_VAR_DATABASE_URL = "FUZZY_JOURNEY_DATABASE_URL"

# Deterministic precedence order for read-only/historical Bearer tokens.
# API key/secret variables are intentionally NOT listed and never treated as Bearer tokens.
UPSTOX_TOKEN_ENV_VARS: tuple[str, ...] = (
    "FUZZY_JOURNEY_UPSTOX_ACCESS_TOKEN",
    "UPSTOX_ACCESS_TOKEN",
    "FUZZY_JOURNEY_UPSTOX_ANALYTICS_TOKEN",
    "UPSTOX_ANALYTICS_TOKEN",
)


class ConfigurationError(ValueError):
    """Raised when configuration is missing, malformed, or violates safety policy."""


class Environment(StrEnum):
    """Allowed runtime environments for the initial non-live research release."""

    DEVELOPMENT = "development"
    RESEARCH = "research"
    PAPER = "paper"
    TEST = "test"


class SecretValue:
    """Immutable wrapper that prevents accidental secret exposure in logs or reprs."""

    __slots__ = ("_value",)
    _value: str

    def __init__(self, value: str) -> None:
        object.__setattr__(self, "_value", value)

    def __setattr__(self, name: str, value: object) -> None:
        """Prevent reassignment after construction."""
        raise AttributeError("SecretValue is immutable.")

    def __delattr__(self, name: str) -> None:
        """Prevent deletion of the wrapped secret."""
        raise AttributeError("SecretValue is immutable.")

    def get_secret_value(self) -> str:
        """Return the raw secret string. Call only at the explicit boundary that needs it."""
        return self._value

    def __repr__(self) -> str:
        return REDACTED

    def __str__(self) -> str:
        return REDACTED

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SecretValue):
            return NotImplemented
        return hmac.compare_digest(
            self._value.encode("utf-8"),
            other._value.encode("utf-8"),
        )


def redact_secrets(text: str, secrets: Iterable[SecretValue | str | None]) -> str:
    """Replace any non-empty secret values present in ``text`` with ``<REDACTED>``."""
    raw_values: list[str] = []
    for item in secrets:
        if item is None:
            continue
        raw = item.get_secret_value() if isinstance(item, SecretValue) else item
        if raw:
            raw_values.append(raw)
    if not raw_values:
        return text
    result = text
    # Longest-first avoids partial masking when one secret contains another.
    for raw in sorted(set(raw_values), key=len, reverse=True):
        result = result.replace(raw, REDACTED)
    return result


class SecretRedactingFilter(logging.Filter):
    """Logging filter that masks configured secret values in formatted log messages."""

    def __init__(self, secrets: Iterable[SecretValue | str | None]) -> None:
        super().__init__()
        self._secrets: tuple[str, ...] = tuple(
            sorted(
                {
                    item.get_secret_value() if isinstance(item, SecretValue) else item
                    for item in secrets
                    if item is not None
                    and (item.get_secret_value() if isinstance(item, SecretValue) else item)
                },
                key=len,
                reverse=True,
            )
        )

    def filter(self, record: logging.LogRecord) -> bool:
        if self._secrets:
            message = record.getMessage()
            redacted = redact_secrets(message, self._secrets)
            if redacted != message:
                record.msg = redacted
                record.args = None
            if record.exc_info is not None:
                exception_text = "".join(traceback.format_exception(*record.exc_info))
                record.exc_text = redact_secrets(exception_text, self._secrets)
                record.exc_info = None
            elif record.exc_text is not None:
                record.exc_text = redact_secrets(record.exc_text, self._secrets)
        return True


def discover_credential_env_vars(
    environ: Mapping[str, str] | None = None,
) -> dict[str, bool]:
    """Return matching env var names and non-empty presence flags only (never values)."""
    source = os.environ if environ is None else environ
    return {
        name: bool(source.get(name, "").strip())
        for name in sorted(source)
        if _CREDENTIAL_NAME_PATTERN.search(name)
    }


def validate_upstox_base_url(raw: str) -> str:
    """Pin authenticated Upstox API requests to the exact official origin.

    Rejects HTTP, alternate hosts, userinfo, explicit/non-default ports,
    unexpected paths, query strings, and fragments (including bare ``?``/``#``).
    """
    cleaned = raw.strip()
    if "?" in cleaned or "#" in cleaned:
        raise ValueError("Upstox base URL must not contain query strings or fragments.")
    parsed = urlsplit(cleaned)
    if parsed.scheme != "https":
        raise ValueError("Upstox base URL must use https:// scheme.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Upstox base URL must not include user information.")
    if parsed.port is not None:
        raise ValueError("Upstox base URL must not specify an explicit port.")
    if parsed.hostname != "api.upstox.com" or parsed.netloc != "api.upstox.com":
        raise ValueError(f"Upstox base URL host must be pinned to {OFFICIAL_UPSTOX_API_ORIGIN}.")
    if parsed.path not in {"", "/"}:
        raise ValueError("Upstox base URL must not include a path.")
    return OFFICIAL_UPSTOX_API_ORIGIN


def validate_upstox_instruments_url(raw: str) -> str:
    """Validate that the BOD instrument master URL is an official Upstox JSON.gz source."""
    cleaned = raw.strip()
    if "?" in cleaned or "#" in cleaned:
        raise ValueError("Upstox instruments URL must not contain query strings or fragments.")
    parsed = urlsplit(cleaned)
    if parsed.scheme != "https":
        raise ValueError("Upstox instruments URL must use https:// scheme.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Upstox instruments URL must not include user information.")
    if parsed.port is not None:
        raise ValueError("Upstox instruments URL must not specify an explicit port.")
    if cleaned not in OFFICIAL_UPSTOX_INSTRUMENTS_URLS:
        allowed = ", ".join(sorted(OFFICIAL_UPSTOX_INSTRUMENTS_URLS))
        raise ValueError(f"Upstox instruments URL must be an official source: {allowed}.")
    return cleaned


def resolve_upstox_bearer_token(
    values: Mapping[str, str],
) -> tuple[SecretValue | None, str | None]:
    """Resolve one Upstox Bearer token from supported access/analytics token aliases.

    Precedence order:
    1. ``FUZZY_JOURNEY_UPSTOX_ACCESS_TOKEN``
    2. ``UPSTOX_ACCESS_TOKEN``
    3. ``FUZZY_JOURNEY_UPSTOX_ANALYTICS_TOKEN``
    4. ``UPSTOX_ANALYTICS_TOKEN``

    If multiple aliases are set to *different* non-empty values, raises
    :class:`ConfigurationError` naming only the conflicting variable names
    (never values). API key/secret variables are never treated as Bearer tokens.
    """
    present: list[tuple[str, SecretValue]] = []
    for var_name in UPSTOX_TOKEN_ENV_VARS:
        token = _optional_secret(values, var_name)
        if token is not None:
            present.append((var_name, token))

    if not present:
        return None, None

    first_name, first_token = present[0]
    conflicting = [name for name, candidate in present[1:] if candidate != first_token]
    if conflicting:
        all_names = ", ".join(name for name, _ in present)
        raise ConfigurationError(
            f"Conflicting Upstox bearer token variables set ({all_names}). "
            "Set only one token value across aliases."
        )
    return first_token, first_name


@dataclass(frozen=True)
class AppConfig:
    """Validated application configuration."""

    env: Environment
    data_dir: Path
    reports_dir: Path
    log_level: str
    timezone: str
    bar_interval: str
    live_trading_enabled: bool
    upstox_base_url: str = DEFAULT_UPSTOX_BASE_URL
    upstox_instruments_url: str = DEFAULT_UPSTOX_INSTRUMENTS_URL
    upstox_access_token: SecretValue | None = field(default=None, repr=False)
    upstox_token_source: str | None = None
    market_data_api_key: SecretValue | None = field(default=None, repr=False)
    market_data_api_secret: SecretValue | None = field(default=None, repr=False)
    database_url: SecretValue | None = field(default=None, repr=False)

    def secret_values(self) -> tuple[SecretValue, ...]:
        """Return configured secret wrappers for passing to :class:`SecretRedactingFilter`."""
        return tuple(
            secret
            for secret in (
                self.upstox_access_token,
                self.market_data_api_key,
                self.market_data_api_secret,
                self.database_url,
            )
            if secret is not None
        )

    def safe_summary(self) -> dict[str, str | bool | None]:
        """Return a redacted mapping safe for structured logging and diagnostics."""
        return {
            "env": self.env.value,
            "data_dir": str(self.data_dir),
            "reports_dir": str(self.reports_dir),
            "log_level": self.log_level,
            "timezone": self.timezone,
            "bar_interval": self.bar_interval,
            "live_trading_enabled": self.live_trading_enabled,
            "upstox_base_url": self.upstox_base_url,
            "upstox_instruments_url": self.upstox_instruments_url,
            "upstox_access_token_configured": self.upstox_access_token is not None,
            "upstox_token_source": self.upstox_token_source,
            "market_data_api_key_configured": self.market_data_api_key is not None,
            "market_data_api_secret_configured": self.market_data_api_secret is not None,
            "database_url_configured": self.database_url is not None,
        }


def load_env_file(path: Path) -> dict[str, str]:
    """Parse a simple UTF-8 ``KEY=VALUE`` file without shell expansion.

    Supported syntax:
    - Blank lines and full-line comments starting with ``#``.
    - ``KEY=VALUE`` pairs where ``KEY`` matches ``^[A-Z][A-Z0-9_]*$``.
    - Optional matching single or double quotes around ``VALUE``.

    Inline ``#`` comments and ``$VAR`` expansion are intentionally unsupported so
    literal characters in passwords or URLs are preserved and shell code is never
    evaluated. Error messages never echo raw line contents.
    """
    if not path.is_file():
        raise ConfigurationError(f"Environment file not found or not a regular file: {path}")

    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigurationError(f"Unable to read environment file {path}: {exc}") from exc

    parsed: dict[str, str] = {}
    for line_no, raw_line in enumerate(content.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in raw_line:
            raise ConfigurationError(
                f"Malformed entry in {path} at line {line_no}: expected KEY=VALUE."
            )
        key_part, value_part = raw_line.split("=", 1)
        key = key_part.strip()
        if not _ENV_KEY_PATTERN.fullmatch(key):
            raise ConfigurationError(f"Invalid variable name in {path} at line {line_no}.")
        if key in parsed:
            raise ConfigurationError(f"Duplicate variable '{key}' in {path} at line {line_no}.")
        value = value_part.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        elif value and value[0] in {'"', "'"}:
            raise ConfigurationError(f"Unterminated quote for '{key}' in {path} at line {line_no}.")
        parsed[key] = value
    return parsed


def _parse_bool(raw: str, var_name: str, errors: list[str]) -> bool | None:
    normalized = raw.strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    errors.append(f"{var_name} must be a boolean (true/false/1/0/yes/no).")
    return None


def _optional_secret(values: Mapping[str, str], var_name: str) -> SecretValue | None:
    raw = values.get(var_name, "")
    stripped = raw.strip()
    return SecretValue(stripped) if stripped else None


def load_config(
    environ: Mapping[str, str] | None = None,
    *,
    env_file: Path | None = None,
) -> AppConfig:
    """Load and validate configuration from environment variables and an optional ``.env`` file.

    Explicit values in ``environ`` (defaulting to ``os.environ``) take precedence
    over entries read from ``env_file``. ``os.environ`` is never mutated.
    Supports Upstox access-token and read-only analytics-token Bearer aliases
    with conflict detection. API key/secret variables are never treated as
    Bearer tokens.
    """
    merged: dict[str, str] = {}
    if env_file is not None:
        merged.update(load_env_file(env_file))
    source_env: Mapping[str, str] = os.environ if environ is None else environ
    merged.update(source_env)

    errors: list[str] = []

    raw_env = merged.get(_VAR_ENV, "").strip().lower()
    env: Environment | None = None
    if not raw_env:
        errors.append(f"{_VAR_ENV} is required (one of: development, research, paper, test).")
    else:
        try:
            env = Environment(raw_env)
        except ValueError:
            errors.append(f"{_VAR_ENV} must be one of: development, research, paper, test.")

    raw_data_dir = merged.get(_VAR_DATA_DIR, "").strip()
    data_dir: Path | None = None
    if not raw_data_dir:
        errors.append(f"{_VAR_DATA_DIR} is required.")
    else:
        data_dir = Path(raw_data_dir)

    raw_reports_dir = merged.get(_VAR_REPORTS_DIR, "./reports").strip()
    reports_dir: Path | None = None
    if not raw_reports_dir:
        errors.append(f"{_VAR_REPORTS_DIR} must not be empty when specified.")
    else:
        reports_dir = Path(raw_reports_dir)

    log_level = merged.get(_VAR_LOG_LEVEL, "INFO").strip().upper()
    if log_level not in _VALID_LOG_LEVELS:
        errors.append(f"{_VAR_LOG_LEVEL} must be one of: {', '.join(sorted(_VALID_LOG_LEVELS))}.")

    timezone = merged.get(_VAR_TIMEZONE, "Asia/Kolkata").strip()
    if not timezone:
        errors.append(f"{_VAR_TIMEZONE} must not be empty when specified.")
    else:
        try:
            ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError):
            errors.append(f"{_VAR_TIMEZONE} is not a recognized IANA timezone.")
        else:
            if timezone != "Asia/Kolkata":
                errors.append(f"{_VAR_TIMEZONE} must be 'Asia/Kolkata' for NSE market data.")

    bar_interval = merged.get(_VAR_BAR_INTERVAL, "5m").strip()
    if bar_interval not in _VALID_BAR_INTERVALS:
        errors.append(
            f"{_VAR_BAR_INTERVAL} must be one of: {', '.join(sorted(_VALID_BAR_INTERVALS))}."
        )

    raw_live = merged.get(_VAR_LIVE_TRADING, "false")
    live_trading = _parse_bool(raw_live, _VAR_LIVE_TRADING, errors)
    if live_trading is True:
        errors.append(
            f"{_VAR_LIVE_TRADING} must be false; live execution is prohibited in this release."
        )

    upstox_base_url = DEFAULT_UPSTOX_BASE_URL
    try:
        upstox_base_url = validate_upstox_base_url(
            merged.get(_VAR_UPSTOX_BASE_URL, DEFAULT_UPSTOX_BASE_URL)
        )
    except ValueError as exc:
        errors.append(f"{_VAR_UPSTOX_BASE_URL}: {exc}")

    upstox_instruments_url = DEFAULT_UPSTOX_INSTRUMENTS_URL
    try:
        upstox_instruments_url = validate_upstox_instruments_url(
            merged.get(_VAR_UPSTOX_INSTRUMENTS_URL, DEFAULT_UPSTOX_INSTRUMENTS_URL)
        )
    except ValueError as exc:
        errors.append(f"{_VAR_UPSTOX_INSTRUMENTS_URL}: {exc}")

    upstox_access_token: SecretValue | None = None
    upstox_token_source: str | None = None
    try:
        upstox_access_token, upstox_token_source = resolve_upstox_bearer_token(merged)
    except ConfigurationError as exc:
        errors.append(str(exc))

    if errors or env is None or data_dir is None or reports_dir is None or live_trading is None:
        details = "; ".join(errors)
        raise ConfigurationError(f"Invalid configuration: {details}")

    return AppConfig(
        env=env,
        data_dir=data_dir,
        reports_dir=reports_dir,
        log_level=log_level,
        timezone=timezone,
        bar_interval=bar_interval,
        live_trading_enabled=live_trading,
        upstox_base_url=upstox_base_url,
        upstox_instruments_url=upstox_instruments_url,
        upstox_access_token=upstox_access_token,
        upstox_token_source=upstox_token_source,
        market_data_api_key=_optional_secret(merged, _VAR_MARKET_DATA_API_KEY),
        market_data_api_secret=_optional_secret(merged, _VAR_MARKET_DATA_API_SECRET),
        database_url=_optional_secret(merged, _VAR_DATABASE_URL),
    )
