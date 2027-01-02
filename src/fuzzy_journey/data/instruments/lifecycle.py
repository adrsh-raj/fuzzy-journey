"""Strict loader and cohort binder for InstrumentLifecycle evidence registries (Phase 3.5)."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path

from fuzzy_journey.data.instruments.master import (
    InstrumentResolutionError,
    validate_nse_eq_instrument_key_format,
)
from fuzzy_journey.data.models import InstrumentIdentityChange, InstrumentLifecycle

LIFECYCLE_REGISTRY_SCHEMA_VERSION = "1.0"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class LifecycleEvidenceError(ValueError):
    """Raised when lifecycle evidence JSON is malformed, ambiguous, or unverifiable."""


def _parse_optional_iso_date(raw: object, label: str) -> date | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not _DATE_RE.fullmatch(raw.strip()):
        raise LifecycleEvidenceError(f"{label} must be a YYYY-MM-DD date string or null.")
    try:
        return date.fromisoformat(raw.strip())
    except ValueError as exc:
        raise LifecycleEvidenceError(f"{label} is not a valid calendar date: {raw!r}.") from exc


def _parse_optional_utc_timestamp(raw: object, label: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise LifecycleEvidenceError(f"{label} must be a non-empty UTC ISO 8601 string or null.")
    cleaned = raw.strip()
    normalized = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise LifecycleEvidenceError(f"{label} is invalid ISO 8601: {raw!r}.") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise LifecycleEvidenceError(f"{label} must be timezone-aware UTC (+00:00).")
    return parsed.isoformat()


def _parse_optional_sha256(raw: object, label: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or _SHA256_RE.fullmatch(raw.strip()) is None:
        raise LifecycleEvidenceError(f"{label} must be a 64-char lowercase hex SHA-256 or null.")
    return raw.strip()


def _parse_one_lifecycle(item: Mapping[str, object], *, label: str) -> InstrumentLifecycle:
    raw_key = item.get("instrument_key")
    if not isinstance(raw_key, str) or not raw_key.strip():
        raise LifecycleEvidenceError(f"{label}.instrument_key must be a non-empty string.")
    try:
        instrument_key = validate_nse_eq_instrument_key_format(raw_key)
    except InstrumentResolutionError as exc:
        raise LifecycleEvidenceError(f"{label}.instrument_key invalid: {exc}") from exc

    key_isin = instrument_key.split("|", 1)[1]
    raw_isin = item.get("isin")
    if raw_isin is not None and (
        not isinstance(raw_isin, str) or raw_isin.strip().upper() != key_isin
    ):
        raise LifecycleEvidenceError(
            f"{label}.isin ({raw_isin!r}) does not match instrument_key ISIN ({key_isin!r})."
        )

    verified = item.get("verified")
    if not isinstance(verified, bool):
        raise LifecycleEvidenceError(f"{label}.verified must be an actual bool.")

    listing_date = _parse_optional_iso_date(item.get("listing_date"), f"{label}.listing_date")
    delisting_date = _parse_optional_iso_date(item.get("delisting_date"), f"{label}.delisting_date")
    if listing_date is not None and delisting_date is not None and delisting_date < listing_date:
        raise LifecycleEvidenceError(f"{label}.delisting_date cannot precede listing_date.")

    raw_source = item.get("source")
    source: str | None
    if raw_source is None:
        source = None
    elif isinstance(raw_source, str) and raw_source.strip():
        source = raw_source.strip()
    else:
        raise LifecycleEvidenceError(f"{label}.source must be a non-empty string or null.")

    source_sha256 = _parse_optional_sha256(item.get("source_sha256"), f"{label}.source_sha256")
    retrieved_at_utc = _parse_optional_utc_timestamp(
        item.get("retrieved_at_utc"), f"{label}.retrieved_at_utc"
    )

    if verified and (source is None or source_sha256 is None or retrieved_at_utc is None):
        raise LifecycleEvidenceError(
            f"{label} sets verified=true but lacks source, lowercase SHA-256, "
            "or timezone-aware UTC retrieved_at_utc."
        )

    raw_changes = item.get("identity_changes", [])
    if not isinstance(raw_changes, list):
        raise LifecycleEvidenceError(f"{label}.identity_changes must be a JSON array.")
    changes: list[InstrumentIdentityChange] = []
    for idx, ch in enumerate(raw_changes):
        ch_label = f"{label}.identity_changes[{idx}]"
        if not isinstance(ch, Mapping):
            raise LifecycleEvidenceError(f"{ch_label} must be a JSON object.")
        eff_date = _parse_optional_iso_date(ch.get("effective_date"), f"{ch_label}.effective_date")
        if eff_date is None:
            raise LifecycleEvidenceError(f"{ch_label}.effective_date is required.")
        text_vals: dict[str, str] = {}
        for fname in ("change_type", "previous_value", "new_value", "source"):
            val = ch.get(fname)
            if not isinstance(val, str) or not val.strip():
                raise LifecycleEvidenceError(f"{ch_label}.{fname} must be a non-empty string.")
            text_vals[fname] = val.strip()
        ch_sha = _parse_optional_sha256(ch.get("source_sha256"), f"{ch_label}.source_sha256")
        if verified and ch_sha is None:
            raise LifecycleEvidenceError(
                f"{ch_label}.source_sha256 is required for verified lifecycle evidence."
            )
        notes_raw = ch.get("notes", "")
        if not isinstance(notes_raw, str):
            raise LifecycleEvidenceError(f"{ch_label}.notes must be a string.")
        changes.append(
            InstrumentIdentityChange(
                effective_date=eff_date,
                change_type=text_vals["change_type"],
                previous_value=text_vals["previous_value"],
                new_value=text_vals["new_value"],
                source=text_vals["source"],
                source_sha256=ch_sha,
                notes=notes_raw,
            )
        )

    notes_raw = item.get("notes", "")
    if not isinstance(notes_raw, str):
        raise LifecycleEvidenceError(f"{label}.notes must be a string.")

    lifecycle = InstrumentLifecycle(
        instrument_key=instrument_key,
        listing_date=listing_date,
        delisting_date=delisting_date,
        verified=verified,
        source=source,
        source_sha256=source_sha256,
        retrieved_at_utc=retrieved_at_utc,
        identity_changes=tuple(changes),
        notes=notes_raw,
    )
    if verified and not lifecycle.has_verified_provenance:
        raise LifecycleEvidenceError(f"{label} failed has_verified_provenance check.")
    return lifecycle


def load_lifecycle_registry(paths: Sequence[Path]) -> tuple[InstrumentLifecycle, ...]:
    """Load and validate one or more single-record or registry lifecycle JSON files.

    Rejects duplicate ``instrument_key`` entries across all supplied files.
    """
    records: list[InstrumentLifecycle] = []
    seen_keys: set[str] = set()
    for path in paths:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LifecycleEvidenceError(
                f"Unable to read lifecycle file {path.name}: {exc}"
            ) from exc
        if not isinstance(payload, Mapping):
            raise LifecycleEvidenceError(f"Lifecycle file {path.name} root must be a JSON object.")

        items: list[tuple[Mapping[str, object], str]] = []
        if "records" in payload:
            schema_ver = payload.get("schema_version")
            if schema_ver != LIFECYCLE_REGISTRY_SCHEMA_VERSION:
                raise LifecycleEvidenceError(
                    f"Unsupported lifecycle registry schema_version {schema_ver!r} in {path.name}."
                )
            raw_records = payload.get("records")
            if not isinstance(raw_records, list) or not raw_records:
                raise LifecycleEvidenceError(
                    f"Lifecycle registry {path.name} 'records' must be a non-empty JSON array."
                )
            for idx, entry in enumerate(raw_records):
                if not isinstance(entry, Mapping):
                    raise LifecycleEvidenceError(
                        f"{path.name}:records[{idx}] must be a JSON object."
                    )
                items.append((entry, f"{path.name}:records[{idx}]"))
        else:
            items.append((payload, path.name))

        for item, label in items:
            record = _parse_one_lifecycle(item, label=label)
            if record.instrument_key in seen_keys:
                raise LifecycleEvidenceError(
                    f"Duplicate lifecycle record for instrument_key {record.instrument_key!r}."
                )
            seen_keys.add(record.instrument_key)
            records.append(record)

    return tuple(sorted(records, key=lambda rec: rec.instrument_key))


def bind_lifecycles_to_cohort(
    lifecycles: Sequence[InstrumentLifecycle],
    cohort_keys: Sequence[str],
) -> dict[str, InstrumentLifecycle]:
    """Enforce an exact 1-to-1 match between lifecycle records and cohort instrument keys."""
    by_key: dict[str, InstrumentLifecycle] = {}
    for lc in lifecycles:
        if lc.instrument_key in by_key:
            raise LifecycleEvidenceError(
                f"Duplicate lifecycle record for instrument_key {lc.instrument_key!r}."
            )
        by_key[lc.instrument_key] = lc

    expected = set(cohort_keys)
    actual = set(by_key)
    missing = sorted(expected - actual)
    unexpected = sorted(actual - expected)
    if missing:
        raise LifecycleEvidenceError(
            f"Missing lifecycle records for cohort keys: {', '.join(missing)}."
        )
    if unexpected:
        raise LifecycleEvidenceError(
            f"Unexpected lifecycle records outside cohort: {', '.join(unexpected)}."
        )
    return by_key
