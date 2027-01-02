"""Validated loader for versioned corporate-action register JSON files (Phase 3.5)."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from fuzzy_journey.data.corporate_actions.models import (
    CORPORATE_ACTION_MAPPING_VERSION,
    AdjustmentPolicyError,
    CorporateActionEvent,
    CorporateActionType,
    PriceBasis,
    resolve_price_basis,
)
from fuzzy_journey.data.instruments.master import (
    InstrumentResolutionError,
    validate_nse_eq_instrument_key_format,
)

CORPORATE_ACTION_REGISTER_SCHEMA_VERSION = "1.0"
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_VALID_EVENT_TYPES = {member.value: member for member in CorporateActionType}


def _parse_iso_date(raw: object, label: str, *, required: bool) -> date | None:
    if raw is None:
        if required:
            raise AdjustmentPolicyError(f"{label} is required.")
        return None
    if not isinstance(raw, str) or not _DATE_RE.fullmatch(raw.strip()):
        raise AdjustmentPolicyError(f"{label} must be a YYYY-MM-DD date string.")
    try:
        return date.fromisoformat(raw.strip())
    except ValueError as exc:
        raise AdjustmentPolicyError(f"{label} is not a valid ISO date: {raw!r}.") from exc


def _optional_str(raw: object, label: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise AdjustmentPolicyError(f"{label} must be a non-empty string or null.")
    return raw.strip()


def _optional_num(raw: object, label: str) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise AdjustmentPolicyError(f"{label} must be a number or null.")
    return float(raw)


@dataclass(frozen=True)
class CorporateActionRegister:
    """Validated corporate-action register with explicit coverage and policy metadata."""

    schema_version: str
    coverage_from: date
    coverage_to: date
    coverage_complete: bool
    coverage_notes: str
    provider_policy_status: PriceBasis
    events: tuple[CorporateActionEvent, ...]
    register_file_sha256: str

    @property
    def source_sha256s(self) -> tuple[str, ...]:
        return tuple(sorted({ev.source_sha256 for ev in self.events}))

    @property
    def type_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for ev in self.events:
            counts[ev.normalized_type.value] = counts.get(ev.normalized_type.value, 0) + 1
        return dict(sorted(counts.items()))

    def coverage_covers(self, requested_from: date, requested_to: date) -> bool:
        return (
            self.coverage_complete
            and self.coverage_from <= requested_from
            and self.coverage_to >= requested_to
        )

    def to_coverage_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "coverage_from": self.coverage_from.isoformat(),
            "coverage_to": self.coverage_to.isoformat(),
            "coverage_complete": self.coverage_complete,
            "coverage_notes": self.coverage_notes,
            "provider_policy_status": self.provider_policy_status.value,
            "event_count": len(self.events),
            "verified_event_count": sum(1 for ev in self.events if ev.verified),
            "unverified_event_count": sum(1 for ev in self.events if not ev.verified),
            "type_counts": self.type_counts,
            "source_sha256s": list(self.source_sha256s),
            "register_file_sha256": self.register_file_sha256,
        }


def load_corporate_action_register(path: Path) -> CorporateActionRegister:
    """Load and strictly validate a corporate-action register JSON file."""
    try:
        raw_bytes = path.read_bytes()
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AdjustmentPolicyError(
            f"Unable to read corporate-action register {path.name}: {exc}"
        ) from exc
    if not isinstance(payload, Mapping):
        raise AdjustmentPolicyError("Corporate-action register root must be a JSON object.")

    schema_ver = payload.get("schema_version")
    if schema_ver != CORPORATE_ACTION_REGISTER_SCHEMA_VERSION:
        raise AdjustmentPolicyError(
            f"Unsupported corporate-action register schema_version {schema_ver!r}."
        )
    cov_from = _parse_iso_date(payload.get("coverage_from"), "coverage_from", required=True)
    cov_to = _parse_iso_date(payload.get("coverage_to"), "coverage_to", required=True)
    if cov_from is None or cov_to is None or cov_to < cov_from:
        raise AdjustmentPolicyError("coverage_to cannot precede coverage_from.")

    cov_complete = payload.get("coverage_complete")
    if not isinstance(cov_complete, bool):
        raise AdjustmentPolicyError("coverage_complete must be an actual bool.")

    cov_notes = payload.get("coverage_notes", "")
    if not isinstance(cov_notes, str):
        raise AdjustmentPolicyError("coverage_notes must be a string.")

    raw_policy = payload.get("provider_policy_status", PriceBasis.UNCONFIRMED.value)
    if not isinstance(raw_policy, str):
        raise AdjustmentPolicyError("provider_policy_status must be a string.")
    policy_basis = resolve_price_basis(raw_policy)

    raw_events = payload.get("events")
    if not isinstance(raw_events, list):
        raise AdjustmentPolicyError("Corporate-action register 'events' must be a JSON array.")

    events: list[CorporateActionEvent] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_events):
        label = f"events[{idx}]"
        if not isinstance(item, Mapping):
            raise AdjustmentPolicyError(f"{label} must be a JSON object.")

        event_id = _optional_str(item.get("event_id"), f"{label}.event_id")
        raw_key = _optional_str(item.get("instrument_key"), f"{label}.instrument_key")
        raw_isin = _optional_str(item.get("isin"), f"{label}.isin")
        native_type = _optional_str(item.get("source_native_type"), f"{label}.source_native_type")
        source_name = _optional_str(item.get("source_name"), f"{label}.source_name")
        source_url = _optional_str(item.get("source_url"), f"{label}.source_url")
        source_sha = _optional_str(item.get("source_sha256"), f"{label}.source_sha256")
        retrieved_at = _optional_str(item.get("retrieved_at_utc"), f"{label}.retrieved_at_utc")
        if (
            event_id is None
            or raw_key is None
            or raw_isin is None
            or native_type is None
            or source_name is None
            or source_url is None
            or source_sha is None
            or retrieved_at is None
        ):
            raise AdjustmentPolicyError(f"{label} is missing required provenance fields.")
        if event_id in seen_ids:
            raise AdjustmentPolicyError(f"Duplicate corporate-action event_id {event_id!r}.")
        seen_ids.add(event_id)

        try:
            instrument_key = validate_nse_eq_instrument_key_format(raw_key)
        except InstrumentResolutionError as exc:
            raise AdjustmentPolicyError(f"{label}.instrument_key invalid: {exc}") from exc
        key_isin = instrument_key.split("|", 1)[1]
        if raw_isin.upper() != key_isin:
            raise AdjustmentPolicyError(
                f"{label}.isin ({raw_isin!r}) does not match instrument_key ISIN ({key_isin!r})."
            )

        raw_norm = item.get("normalized_type")
        if not isinstance(raw_norm, str) or not raw_norm.strip():
            raise AdjustmentPolicyError(f"{label}.normalized_type must be a non-empty string.")
        norm_type = _VALID_EVENT_TYPES.get(raw_norm.strip(), CorporateActionType.OTHER)
        verified = item.get("verified", False)
        if not isinstance(verified, bool):
            raise AdjustmentPolicyError(f"{label}.verified must be an actual bool.")
        if raw_norm.strip() not in _VALID_EVENT_TYPES and verified:
            raise AdjustmentPolicyError(
                f"{label} uses unmapped normalized_type {raw_norm!r}; cannot be verified=true."
            )
        if cov_complete and not verified:
            raise AdjustmentPolicyError(
                f"coverage_complete=true requires all events to be verified ({event_id!r})."
            )

        ev = CorporateActionEvent(
            event_id=event_id,
            instrument_key=instrument_key,
            isin=key_isin,
            source_native_type=native_type,
            normalized_type=norm_type,
            ex_date=_parse_iso_date(item.get("ex_date"), f"{label}.ex_date", required=False),
            announcement_date=_parse_iso_date(
                item.get("announcement_date"), f"{label}.announcement_date", required=False
            ),
            record_date=_parse_iso_date(
                item.get("record_date"), f"{label}.record_date", required=False
            ),
            effective_date=_parse_iso_date(
                item.get("effective_date"), f"{label}.effective_date", required=False
            ),
            known_at_utc=_optional_str(item.get("known_at_utc"), f"{label}.known_at_utc"),
            source_name=source_name,
            source_url=source_url,
            source_sha256=source_sha.lower(),
            retrieved_at_utc=retrieved_at,
            mapping_rule_version=str(
                item.get("mapping_rule_version", CORPORATE_ACTION_MAPPING_VERSION)
            ),
            ratio_numerator=_optional_num(item.get("ratio_numerator"), f"{label}.ratio_numerator"),
            ratio_denominator=_optional_num(
                item.get("ratio_denominator"), f"{label}.ratio_denominator"
            ),
            cash_amount=_optional_num(item.get("cash_amount"), f"{label}.cash_amount"),
            currency=_optional_str(item.get("currency"), f"{label}.currency"),
            verified=verified,
            evidence_notes=str(item.get("evidence_notes", "")),
        )
        events.append(ev)

    return CorporateActionRegister(
        schema_version=CORPORATE_ACTION_REGISTER_SCHEMA_VERSION,
        coverage_from=cov_from,
        coverage_to=cov_to,
        coverage_complete=cov_complete,
        coverage_notes=cov_notes,
        provider_policy_status=policy_basis,
        events=tuple(sorted(events, key=lambda ev: (ev.instrument_key, ev.event_id))),
        register_file_sha256=hashlib.sha256(raw_bytes).hexdigest(),
    )
