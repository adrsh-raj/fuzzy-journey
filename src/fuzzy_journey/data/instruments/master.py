"""Parse official Upstox BOD JSON instrument master and resolve NSE cash equities."""

from __future__ import annotations

import gzip
import io
import json
import math
import re
from collections.abc import Mapping, Sequence
from pathlib import Path

import yaml

from fuzzy_journey.data.models import InstrumentRecord

MAX_DECOMPRESSED_BYTES = 100 * 1024 * 1024  # 100 MiB safety cap for gzipped JSON.
# Verified against all 2,845 NSE_EQ/EQ/NSE records in Upstox BOD NSE.json.gz (2026-12-31).
NSE_EQ_INSTRUMENT_KEY_PATTERN = re.compile(r"^NSE_EQ\|[A-Z]{2}[A-Z0-9]{9}[0-9]$")


class InstrumentResolutionError(LookupError):
    """Raised when a symbol or key cannot be resolved uniquely in the NSE EQ master."""


class WatchlistError(ValueError):
    """Raised when a watchlist YAML file is malformed or violates Phase 1 scope."""


def validate_nse_eq_instrument_key_format(instrument_key: str) -> str:
    """Validate that an instrument key matches the NSE cash-equity ISIN key format.

    Format checks alone do NOT prove an instrument is NSE_EQ/EQ/NSE (debt/ETF
    securities also share the ``NSE_EQ|`` prefix); callers must also verify
    membership in the official instrument master.
    """
    cleaned = instrument_key.strip()
    if not cleaned:
        raise InstrumentResolutionError("instrument_key must not be empty.")
    if not NSE_EQ_INSTRUMENT_KEY_PATTERN.fullmatch(cleaned):
        raise InstrumentResolutionError(
            "instrument_key must match NSE cash-equity format 'NSE_EQ|<ISIN>' "
            "(F&O, index, BSE, and malformed keys are rejected in Phase 1)."
        )
    return cleaned


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _optional_float(entry: Mapping[str, object], key: str) -> float | None:
    value = entry.get(key)
    if value is None:
        return None
    if _is_number(value):
        return float(value)  # type: ignore[arg-type]
    return None


def _optional_int(entry: Mapping[str, object], key: str) -> int | None:
    value = entry.get(key)
    if value is None:
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _parse_cas_eligible(entry: Mapping[str, object]) -> tuple[bool | None, str]:
    """Parse tri-state ``cas_eligible`` without coercing ints/strings to bool."""
    if "cas_eligible" not in entry or entry["cas_eligible"] is None:
        return None, "missing"
    value = entry["cas_eligible"]
    if isinstance(value, bool):
        return value, ("eligible" if value else "not_eligible")
    return None, "malformed"


def _required_str(entry: Mapping[str, object], key: str) -> str:
    value = entry.get(key)
    if not isinstance(value, str) or not value.strip():
        raise WatchlistError(f"Instrument record missing required string field '{key}'.")
    return value.strip()


def _decompress_bounded(raw_bytes: bytes, *, max_bytes: int = MAX_DECOMPRESSED_BYTES) -> bytes:
    chunks: list[bytes] = []
    total = 0
    with gzip.GzipFile(fileobj=io.BytesIO(raw_bytes), mode="rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise WatchlistError(
                    f"Decompressed instrument master exceeded {max_bytes} byte limit."
                )
            chunks.append(chunk)
    return b"".join(chunks)


def parse_instrument_master(
    raw_bytes: bytes,
    *,
    source_url: str,
    downloaded_at: str,
    is_gzipped: bool | None = None,
) -> tuple[tuple[InstrumentRecord, ...], int]:
    """Parse an Upstox BOD instrument JSON payload and keep NSE cash equities only.

    Filters strictly to ``segment == "NSE_EQ"``, ``instrument_type == "EQ"``, and
    ``exchange == "NSE"``. Uses ``instrument_key`` as the primary identifier;
    ``exchange_token`` is stored only as descriptive metadata.

    Returns ``(filtered_records, total_raw_record_count)``.
    """
    use_gzip = raw_bytes[:2] == b"\x1f\x8b" if is_gzipped is None else is_gzipped
    try:
        payload_bytes = _decompress_bounded(raw_bytes) if use_gzip else raw_bytes
        decoded = json.loads(payload_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WatchlistError(f"Failed to decode instrument master JSON: {exc}") from exc

    if not isinstance(decoded, list):
        raise WatchlistError("Instrument master payload must be a JSON array.")

    filtered: list[InstrumentRecord] = []
    seen_keys: set[str] = set()
    for item in decoded:
        if not isinstance(item, Mapping):
            raise WatchlistError("Instrument master array contains a non-object entry.")
        if (
            item.get("segment") != "NSE_EQ"
            or item.get("instrument_type") != "EQ"
            or item.get("exchange") != "NSE"
        ):
            continue

        instrument_key = _required_str(item, "instrument_key")
        isin = _required_str(item, "isin").upper()
        if not re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}[0-9]", isin):
            raise WatchlistError(f"Invalid ISIN for NSE EQ instrument '{instrument_key}'.")
        try:
            validate_nse_eq_instrument_key_format(instrument_key)
        except InstrumentResolutionError as exc:
            raise WatchlistError(f"Invalid NSE EQ instrument key: {exc}") from exc
        if instrument_key != f"NSE_EQ|{isin}":
            raise WatchlistError("instrument_key ISIN suffix must match the record ISIN.")
        tick_size = _optional_float(item, "tick_size")
        if tick_size is None or not math.isfinite(tick_size) or tick_size <= 0.0:
            raise WatchlistError(
                f"Instrument '{instrument_key}' tick_size must be finite and positive."
            )
        lot_size = _optional_int(item, "lot_size")
        if lot_size is None or lot_size <= 0:
            raise WatchlistError(
                f"Instrument '{instrument_key}' lot_size must be a positive integer."
            )
        if instrument_key in seen_keys:
            raise WatchlistError(f"Duplicate instrument_key '{instrument_key}' in NSE_EQ master.")
        seen_keys.add(instrument_key)

        raw_token = item.get("exchange_token")
        exchange_token = (
            raw_token.strip()
            if isinstance(raw_token, str) and raw_token.strip()
            else (
                str(raw_token)
                if isinstance(raw_token, int) and not isinstance(raw_token, bool)
                else None
            )
        )

        cas_eligible, cas_eligible_status = _parse_cas_eligible(item)

        filtered.append(
            InstrumentRecord(
                trading_symbol=_required_str(item, "trading_symbol"),
                name=_required_str(item, "name"),
                isin=isin,
                instrument_key=instrument_key,
                exchange="NSE",
                segment="NSE_EQ",
                instrument_type="EQ",
                tick_size=tick_size,
                lot_size=lot_size,
                exchange_token=exchange_token,
                source=source_url,
                downloaded_at=downloaded_at,
                cas_eligible=cas_eligible,
                cas_eligible_status=cas_eligible_status,
                tick_size_unit_status="unconfirmed",
            )
        )

    return tuple(filtered), len(decoded)


def require_verified_tick_size_unit(record: InstrumentRecord) -> float:
    """Return ``tick_size`` only when its unit semantics are explicitly verified.

    Refuses implicit unit conversion or price rounding while Upstox's official
    instrument documentation omits whether ``tick_size`` is in rupees or paise.
    """
    if record.tick_size is None or not math.isfinite(record.tick_size) or record.tick_size <= 0.0:
        raise ValueError(f"Instrument '{record.instrument_key}' lacks a finite positive tick_size.")
    if record.tick_size_unit_status != "verified":
        raise ValueError(
            f"Instrument '{record.instrument_key}' tick_size={record.tick_size!r} has "
            f"unit status {record.tick_size_unit_status!r}; unit interpretation (rupees vs "
            "paise) is unconfirmed. Refusing implicit conversion or price rounding."
        )
    return record.tick_size


def load_watchlist(path: Path) -> tuple[str, ...]:
    """Load and validate an NSE cash-equity watchlist YAML configuration."""
    if not path.is_file():
        raise WatchlistError(f"Watchlist file not found: {path}")
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise WatchlistError(f"Unable to read watchlist {path}: {exc}") from exc

    if not isinstance(loaded, Mapping):
        raise WatchlistError("Watchlist YAML root must be a mapping.")

    if loaded.get("exchange") != "NSE":
        raise WatchlistError("Watchlist exchange must be 'NSE' in Phase 1.")
    if loaded.get("segment") != "NSE_EQ":
        raise WatchlistError("Watchlist segment must be 'NSE_EQ' in Phase 1.")
    if loaded.get("instrument_type") != "EQ":
        raise WatchlistError("Watchlist instrument_type must be 'EQ' in Phase 1.")

    raw_symbols = loaded.get("symbols")
    if not isinstance(raw_symbols, list) or not raw_symbols:
        raise WatchlistError("Watchlist 'symbols' must be a non-empty list.")

    symbols: list[str] = []
    seen: set[str] = set()
    for entry in raw_symbols:
        if not isinstance(entry, str) or not entry.strip():
            raise WatchlistError("Watchlist symbols must be non-empty strings.")
        normalized = entry.strip().upper()
        if normalized in seen:
            raise WatchlistError(f"Duplicate symbol '{normalized}' in watchlist.")
        seen.add(normalized)
        symbols.append(normalized)
    return tuple(symbols)


def resolve_instrument(
    symbol: str,
    instruments: Sequence[InstrumentRecord],
) -> InstrumentRecord:
    """Resolve one NSE EQ trading symbol to a unique ``InstrumentRecord``.

    Raises :class:`InstrumentResolutionError` if zero or multiple instruments match.
    Never substitutes a different symbol or uses ``exchange_token`` as identity.
    """
    target = symbol.strip().upper()
    if not target:
        raise InstrumentResolutionError("Trading symbol must not be empty.")

    matches = [
        record
        for record in instruments
        if record.exchange == "NSE"
        and record.segment == "NSE_EQ"
        and record.instrument_type == "EQ"
        and record.trading_symbol.strip().upper() == target
    ]
    if not matches:
        raise InstrumentResolutionError(f"No NSE_EQ/EQ match found for symbol '{target}'.")
    if len(matches) > 1:
        keys = ", ".join(sorted(m.instrument_key for m in matches))
        raise InstrumentResolutionError(
            f"Ambiguous NSE_EQ/EQ matches for symbol '{target}': {keys}."
        )
    return matches[0]


def resolve_instrument_by_key(
    instrument_key: str,
    instruments: Sequence[InstrumentRecord],
) -> InstrumentRecord:
    """Validate format and resolve one ``instrument_key`` against the NSE EQ master.

    Rejects non-NSE_EQ prefixes, malformed keys, unknown keys, non-EQ instruments,
    and ambiguous mappings.
    """
    cleaned = validate_nse_eq_instrument_key_format(instrument_key)
    matches = [
        record
        for record in instruments
        if record.exchange == "NSE"
        and record.segment == "NSE_EQ"
        and record.instrument_type == "EQ"
        and record.instrument_key.strip() == cleaned
    ]
    if not matches:
        raise InstrumentResolutionError(
            f"instrument_key '{cleaned}' was not found in the official NSE_EQ/EQ/NSE master."
        )
    if len(matches) > 1:
        symbols = ", ".join(sorted(m.trading_symbol for m in matches))
        raise InstrumentResolutionError(
            f"Ambiguous NSE_EQ/EQ matches for instrument_key '{cleaned}': {symbols}."
        )
    return matches[0]


def resolve_watchlist(
    symbols: Sequence[str],
    instruments: Sequence[InstrumentRecord],
) -> tuple[dict[str, InstrumentRecord], dict[str, str]]:
    """Resolve all symbols, returning ``(resolved_by_symbol, unresolved_reasons)``."""
    resolved: dict[str, InstrumentRecord] = {}
    unresolved: dict[str, str] = {}
    for symbol in symbols:
        key = symbol.strip().upper()
        try:
            resolved[key] = resolve_instrument(key, instruments)
        except InstrumentResolutionError as exc:
            unresolved[key] = str(exc)
    return resolved, unresolved
