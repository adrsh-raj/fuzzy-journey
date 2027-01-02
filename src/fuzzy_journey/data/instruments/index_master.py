"""Strict Upstox BOD index-master parser and resolver for NSE price indices.

Intentionally separate from :mod:`fuzzy_journey.data.instruments.master`:
- Equity parser/resolver rejects ``NSE_INDEX`` records.
- Index parser/resolver rejects ``NSE_EQ`` records and makes zero ISIN,
  tick-size, lot-size, or CAS-eligibility assumptions.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence

from fuzzy_journey.data.instruments.master import (
    InstrumentResolutionError,
    WatchlistError,
    _decompress_bounded,
    _required_str,
)
from fuzzy_journey.data.models import IndexInstrumentRecord

# Allows spaces because Upstox official key is literally 'NSE_INDEX|Nifty 50'.
NSE_INDEX_INSTRUMENT_KEY_PATTERN = re.compile(r"^NSE_INDEX\|[A-Za-z0-9][A-Za-z0-9 ._-]*$")


def validate_nse_index_instrument_key_format(instrument_key: str) -> str:
    """Validate that ``instrument_key`` matches ``NSE_INDEX|<name>`` (rejects equities/F&O)."""
    cleaned = instrument_key.strip()
    if not cleaned:
        raise InstrumentResolutionError("Index instrument_key must not be empty.")
    if not NSE_INDEX_INSTRUMENT_KEY_PATTERN.fullmatch(cleaned):
        raise InstrumentResolutionError(
            "Index instrument_key must match 'NSE_INDEX|<name>' "
            f"(got {instrument_key!r}; equities, F&O, and BSE keys are rejected)."
        )
    return cleaned


def parse_index_master(
    raw_bytes: bytes,
    *,
    source_url: str,
    downloaded_at: str,
    is_gzipped: bool | None = None,
) -> tuple[tuple[IndexInstrumentRecord, ...], int]:
    """Parse an Upstox BOD NSE JSON payload and retain ``NSE_INDEX/INDEX/NSE`` records only."""
    use_gzip = raw_bytes[:2] == b"\x1f\x8b" if is_gzipped is None else is_gzipped
    try:
        payload_bytes = _decompress_bounded(raw_bytes) if use_gzip else raw_bytes
        decoded = json.loads(payload_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WatchlistError(f"Failed to decode index instrument master JSON: {exc}") from exc

    if not isinstance(decoded, list):
        raise WatchlistError("Instrument master payload must be a JSON array.")

    filtered: list[IndexInstrumentRecord] = []
    seen_keys: set[str] = set()
    for item in decoded:
        if not isinstance(item, Mapping):
            raise WatchlistError("Instrument master array contains a non-object entry.")
        if (
            item.get("segment") != "NSE_INDEX"
            or item.get("instrument_type") != "INDEX"
            or item.get("exchange") != "NSE"
        ):
            continue

        raw_key = _required_str(item, "instrument_key")
        try:
            instrument_key = validate_nse_index_instrument_key_format(raw_key)
        except InstrumentResolutionError as exc:
            raise WatchlistError(f"Invalid NSE_INDEX instrument key: {exc}") from exc
        if instrument_key in seen_keys:
            raise WatchlistError(
                f"Duplicate instrument_key '{instrument_key}' in NSE_INDEX master."
            )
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
        # Intentionally ignore equity-only fields: isin, tick_size, lot_size, cas_eligible.
        filtered.append(
            IndexInstrumentRecord(
                trading_symbol=_required_str(item, "trading_symbol"),
                name=_required_str(item, "name"),
                instrument_key=instrument_key,
                exchange="NSE",
                segment="NSE_INDEX",
                instrument_type="INDEX",
                exchange_token=exchange_token,
                source=source_url,
                downloaded_at=downloaded_at,
            )
        )
    return tuple(filtered), len(decoded)


def resolve_index_instrument(
    name_or_symbol: str,
    indices: Sequence[IndexInstrumentRecord],
) -> IndexInstrumentRecord:
    """Resolve one NSE index by exact name or trading symbol (never substitutes equities)."""
    target = name_or_symbol.strip().lower()
    if not target:
        raise InstrumentResolutionError("Index name or symbol must not be empty.")

    matches = [
        rec
        for rec in indices
        if rec.exchange == "NSE"
        and rec.segment == "NSE_INDEX"
        and rec.instrument_type == "INDEX"
        and (rec.name.strip().lower() == target or rec.trading_symbol.strip().lower() == target)
    ]
    if not matches:
        raise InstrumentResolutionError(
            f"No NSE_INDEX/INDEX match found for '{name_or_symbol.strip()}'."
        )
    if len(matches) > 1:
        keys = ", ".join(sorted(m.instrument_key for m in matches))
        raise InstrumentResolutionError(
            f"Ambiguous NSE_INDEX/INDEX matches for '{name_or_symbol.strip()}': {keys}."
        )
    return matches[0]


def resolve_index_instrument_by_key(
    instrument_key: str,
    indices: Sequence[IndexInstrumentRecord],
) -> IndexInstrumentRecord:
    """Validate format and resolve one ``NSE_INDEX|<name>`` key uniquely."""
    cleaned = validate_nse_index_instrument_key_format(instrument_key)
    matches = [
        rec
        for rec in indices
        if rec.exchange == "NSE"
        and rec.segment == "NSE_INDEX"
        and rec.instrument_type == "INDEX"
        and rec.instrument_key.strip() == cleaned
    ]
    if not matches:
        raise InstrumentResolutionError(
            f"Index instrument_key '{cleaned}' not found in official NSE_INDEX/INDEX/NSE master."
        )
    if len(matches) > 1:
        raise InstrumentResolutionError(
            f"Ambiguous NSE_INDEX/INDEX matches for instrument_key '{cleaned}'."
        )
    return matches[0]
