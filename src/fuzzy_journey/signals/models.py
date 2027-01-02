"""Immutable models for Phase 4 signal records, explanations, and firewall context."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Literal, TypeVar
from zoneinfo import ZoneInfo

from fuzzy_journey.signals.config import (
    FIREWALL_POLICY_VERSION,
    SIGNAL_ENGINE_VERSION,
    SIGNAL_SCHEMA_VERSION,
)

SignalAction = Literal["BUY SETUP", "SELL SETUP", "WAIT", "NO TRADE"]
SignalLifecycleState = Literal["forming", "confirmed", "invalidated", "expired"]
CalendarCoverageStatus = Literal["VERIFIED", "PARTIAL", "UNKNOWN"]
DataTruthGateStatus = Literal["PASS", "PARTIAL", "BLOCKED"]
ConfidenceCalibrationStatus = Literal["NOT_CALIBRATED", "INDEPENDENTLY_CALIBRATED"]

REQUIRED_SIGNAL_INTERVAL = "5m"
REQUIRED_BAR_DURATION = timedelta(minutes=5)
IST_TIMEZONE = ZoneInfo("Asia/Kolkata")

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_T = TypeVar("_T")

SIGNAL_DISCLAIMER = (
    "Informational research signal engine only. Not investment advice, not ML-calibrated "
    "probability, and not connected to any broker or live order execution."
)


def parse_utc_iso_strict(raw: object, name: str) -> datetime:
    """Parse an explicit timezone-aware UTC ISO 8601 timestamp string."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{name} must be a non-empty UTC ISO 8601 string.")
    cleaned = raw.strip()
    normalized = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"{name} has invalid ISO 8601 timestamp {raw!r}.") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise ValueError(f"{name} must be timezone-aware UTC (+00:00), got {raw!r}.")
    return parsed.astimezone(UTC)


def _copy_tuple(value: object, elem_type: type[_T], name: str) -> tuple[_T, ...]:
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Sequence):
        raise TypeError(f"{name} must be a non-string sequence of {elem_type.__name__}.")
    items: list[_T] = []
    for idx, item in enumerate(value):
        if not isinstance(item, elem_type):
            raise TypeError(
                f"{name}[{idx}] must be {elem_type.__name__} (got {type(item).__name__})."
            )
        items.append(item)
    return tuple(items)


def _require_sha256(value: object, name: str) -> str:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a 64-character lowercase hex SHA-256 digest.")
    return value


def _freeze_mapping(mapping: Mapping[str, object], name: str) -> MappingProxyType[str, object]:
    if not isinstance(mapping, Mapping):
        raise TypeError(f"{name} must be a mapping.")
    copied: dict[str, object] = {}
    for k, v in mapping.items():
        if not isinstance(k, str) or not k:
            raise ValueError(f"{name} keys must be non-empty strings.")
        if isinstance(v, float) and not math.isfinite(v):
            raise ValueError(f"{name}[{k!r}] must be finite.")
        if isinstance(v, list):
            copied[k] = tuple(v)
        elif isinstance(v, Mapping):
            copied[k] = _freeze_mapping({str(sk): sv for sk, sv in v.items()}, f"{name}.{k}")
        else:
            copied[k] = v
    return MappingProxyType(copied)


def _unfreeze_value(value: object) -> object:
    if isinstance(value, MappingProxyType):
        return {k: _unfreeze_value(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_unfreeze_value(v) for v in value]
    return value


class SignalInputError(ValueError):
    """Raised when Phase 4 signal engine inputs violate contract or ordering rules."""


@dataclass(frozen=True)
class DataQualityContext:
    """Explicit upstream data-quality metadata required for fail-closed gating.

    Defaults are strictly conservative / fail-closed (``data_truth_gate_status="BLOCKED"``,
    ``calendar_status="UNKNOWN"``, ``membership_verified_in_index=None``,
    ``provenance_verified=None``).
    """

    evaluation_as_of_utc: str
    data_truth_gate_status: DataTruthGateStatus = "BLOCKED"
    calendar_status: CalendarCoverageStatus = "UNKNOWN"
    expected_session_complete_so_far: bool | None = None
    quarantined_or_corrupt_detected: bool = False
    session_schedule_ambiguous: bool = False
    membership_verified_in_index: bool | None = None
    provenance_verified: bool | None = None
    cas_policy_confirmed: bool = False
    has_unhandled_corporate_action: bool = False
    input_dataset_fingerprint: str | None = None
    extra_blocking_codes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        norm = parse_utc_iso_strict(self.evaluation_as_of_utc, "evaluation_as_of_utc").isoformat()
        object.__setattr__(self, "evaluation_as_of_utc", norm)
        if self.data_truth_gate_status not in ("PASS", "PARTIAL", "BLOCKED"):
            raise ValueError(f"Invalid data_truth_gate_status {self.data_truth_gate_status!r}.")
        if self.calendar_status not in ("VERIFIED", "PARTIAL", "UNKNOWN"):
            raise ValueError(f"Invalid calendar_status {self.calendar_status!r}.")
        for opt_bool in (
            "expected_session_complete_so_far",
            "membership_verified_in_index",
            "provenance_verified",
        ):
            val = getattr(self, opt_bool)
            if val is not None and not isinstance(val, bool):
                raise TypeError(f"{opt_bool} must be bool or None.")
        for req_bool in (
            "quarantined_or_corrupt_detected",
            "session_schedule_ambiguous",
            "cas_policy_confirmed",
            "has_unhandled_corporate_action",
        ):
            if not isinstance(getattr(self, req_bool), bool):
                raise TypeError(f"{req_bool} must be an actual bool.")
        if self.input_dataset_fingerprint is not None:
            _require_sha256(self.input_dataset_fingerprint, "input_dataset_fingerprint")
        object.__setattr__(
            self,
            "extra_blocking_codes",
            tuple(sorted(set(_copy_tuple(self.extra_blocking_codes, str, "extra_blocking_codes")))),
        )


@dataclass(frozen=True)
class InvalidationCondition:
    """Explicit machine-readable condition that invalidates an emitted setup."""

    code: str
    metric: str
    operator: str
    threshold: str
    description: str

    def to_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "metric": self.metric,
            "operator": self.operator,
            "threshold": self.threshold,
            "description": self.description,
        }


@dataclass(frozen=True)
class ConfidenceAssessment:
    """Explicit calibration guard: confidence value allowed ONLY if independently calibrated."""

    value: float | None = None
    calibration_status: ConfidenceCalibrationStatus = "NOT_CALIBRATED"
    calibration_ref: str | None = None

    def __post_init__(self) -> None:
        if self.calibration_status not in ("NOT_CALIBRATED", "INDEPENDENTLY_CALIBRATED"):
            raise ValueError(f"Invalid calibration_status {self.calibration_status!r}.")
        if self.value is not None:
            if isinstance(self.value, bool) or not isinstance(self.value, (int, float)):
                raise TypeError("confidence.value must be a float in [0, 1] or None.")
            fval = float(self.value)
            if not math.isfinite(fval) or not (0.0 <= fval <= 1.0):
                raise ValueError(f"confidence.value must lie in [0, 1] (got {self.value!r}).")
            if self.calibration_status != "INDEPENDENTLY_CALIBRATED":
                raise ValueError(
                    "Un-calibrated confidence values are forbidden; "
                    "calibration_status must be 'INDEPENDENTLY_CALIBRATED'."
                )
            if not self.calibration_ref or not self.calibration_ref.strip():
                raise ValueError(
                    "Independently calibrated confidence requires a non-empty calibration_ref."
                )
            object.__setattr__(self, "value", fval)

    def to_dict(self) -> dict[str, object]:
        return {
            "value": self.value,
            "calibration_status": self.calibration_status,
            "calibration_ref": self.calibration_ref,
        }


@dataclass(frozen=True)
class SignalExplanation:
    """Complete auditable explanation attached to every emitted signal event."""

    summary: str
    data_quality_summary: str
    evaluated_conditions: tuple[str, ...]
    blocking_reason_codes: tuple[str, ...]
    invalidation_summary: str
    disclaimer: str = SIGNAL_DISCLAIMER

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "evaluated_conditions",
            _copy_tuple(self.evaluated_conditions, str, "evaluated_conditions"),
        )
        object.__setattr__(
            self,
            "blocking_reason_codes",
            _copy_tuple(self.blocking_reason_codes, str, "blocking_reason_codes"),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "summary": self.summary,
            "data_quality_summary": self.data_quality_summary,
            "evaluated_conditions": list(self.evaluated_conditions),
            "blocking_reason_codes": list(self.blocking_reason_codes),
            "invalidation_summary": self.invalidation_summary,
            "disclaimer": self.disclaimer,
        }


def validate_five_minute_bar_contract(
    *,
    interval: object,
    bar_start_utc: object,
    bar_end_utc: object,
    available_at_utc: object | None = None,
    exchange_local_date: object | None = None,
    exchange_local_time: object | None = None,
) -> tuple[datetime, datetime]:
    """Enforce the strict 5-minute bar interval, duration, UTC grid, and IST consistency."""
    if interval != REQUIRED_SIGNAL_INTERVAL:
        raise SignalInputError(
            f"Phase 4 signals require interval={REQUIRED_SIGNAL_INTERVAL!r} (got {interval!r})."
        )
    try:
        start_dt = parse_utc_iso_strict(bar_start_utc, "bar_start_utc")
        end_dt = parse_utc_iso_strict(bar_end_utc, "bar_end_utc")
    except ValueError as exc:
        raise SignalInputError(str(exc)) from exc
    if end_dt - start_dt != REQUIRED_BAR_DURATION:
        raise SignalInputError(
            f"Strict 5m bar contract requires bar_end_utc - bar_start_utc == 300s "
            f"(got {(end_dt - start_dt).total_seconds()}s)."
        )
    if start_dt.second != 0 or start_dt.microsecond != 0 or start_dt.minute % 5 != 0:
        raise SignalInputError(
            f"bar_start_utc must align to an exact 5-minute boundary (got {bar_start_utc!r})."
        )
    if available_at_utc is not None:
        try:
            avail_dt = parse_utc_iso_strict(available_at_utc, "available_at_utc")
        except ValueError as exc:
            raise SignalInputError(str(exc)) from exc
        if avail_dt != end_dt:
            raise SignalInputError(
                f"available_at_utc ({available_at_utc!r}) must equal bar_end_utc ({bar_end_utc!r})."
            )
    if exchange_local_date is not None or exchange_local_time is not None:
        ist_dt = start_dt.astimezone(IST_TIMEZONE)
        expected_date = ist_dt.strftime("%Y-%m-%d")
        expected_time = ist_dt.strftime("%H:%M:%S")
        if exchange_local_date is not None and exchange_local_date != expected_date:
            raise SignalInputError(
                f"exchange_local_date ({exchange_local_date!r}) does not match "
                f"IST date of bar_start_utc ({expected_date!r})."
            )
        if exchange_local_time is not None and exchange_local_time != expected_time:
            raise SignalInputError(
                f"exchange_local_time ({exchange_local_time!r}) does not match "
                f"IST time of bar_start_utc ({expected_time!r})."
            )
    return start_dt, end_dt


def compute_signal_id(identity_payload: Mapping[str, object]) -> str:
    """Compute SHA-256 over the complete canonical immutable event payload (excluding signal_id)."""
    if "signal_id" in identity_payload:
        raise ValueError("identity_payload must not contain 'signal_id'.")
    encoded = json.dumps(
        dict(identity_payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class SignalRecord:
    """Immutable Phase 4 signal evaluation event."""

    signal_id: str
    exchange: str
    segment: str
    instrument_key: str
    trading_symbol: str | None
    interval: str
    bar_start_utc: str
    bar_end_utc: str
    signal_timestamp_utc: str
    data_watermark_utc: str
    exchange_local_date: str
    exchange_local_time: str
    action: SignalAction
    lifecycle_state: SignalLifecycleState
    informational_only: bool
    long_only_cash_mode: bool
    is_closed_bar_immutable: bool
    rule_id: str
    rule_version: str
    rule_approval_status: str
    signal_schema_version: str
    signal_engine_version: str
    firewall_policy_version: str
    config_hash: str
    firewall_passed: bool
    reason_codes: tuple[str, ...]
    input_features: Mapping[str, object]
    invalidation_conditions: tuple[InvalidationCondition, ...]
    expires_after_bars: int | None
    expires_after_bar_start_utc: str | None
    confidence: ConfidenceAssessment
    explanation: SignalExplanation
    input_dataset_fingerprint: str | None = None
    supersedes_signal_id: str | None = None
    active_setup_signal_id: str | None = None

    def __post_init__(self) -> None:
        _require_sha256(self.signal_id, "signal_id")
        _require_sha256(self.config_hash, "config_hash")
        if self.input_dataset_fingerprint is not None:
            _require_sha256(self.input_dataset_fingerprint, "input_dataset_fingerprint")
        if self.supersedes_signal_id is not None:
            _require_sha256(self.supersedes_signal_id, "supersedes_signal_id")
        if self.active_setup_signal_id is not None:
            _require_sha256(self.active_setup_signal_id, "active_setup_signal_id")
        if self.supersedes_signal_id is not None and self.active_setup_signal_id is not None:
            raise ValueError(
                "A lifecycle closing event cannot simultaneously reference active_setup_signal_id."
            )
        if self.lifecycle_state in ("invalidated", "expired") and self.supersedes_signal_id is None:
            raise ValueError(
                f"{self.lifecycle_state!r} lifecycle event requires supersedes_signal_id."
            )
        if self.action not in ("BUY SETUP", "SELL SETUP", "WAIT", "NO TRADE"):
            raise ValueError(f"Invalid signal action {self.action!r}.")
        if self.lifecycle_state not in ("forming", "confirmed", "invalidated", "expired"):
            raise ValueError(f"Invalid lifecycle_state {self.lifecycle_state!r}.")
        if self.signal_schema_version != SIGNAL_SCHEMA_VERSION:
            raise ValueError("signal_schema_version must match controlled constant.")
        if self.signal_engine_version != SIGNAL_ENGINE_VERSION:
            raise ValueError("signal_engine_version must match controlled constant.")
        if self.firewall_policy_version != FIREWALL_POLICY_VERSION:
            raise ValueError("firewall_policy_version must match controlled constant.")
        _, end_dt = validate_five_minute_bar_contract(
            interval=self.interval,
            bar_start_utc=self.bar_start_utc,
            bar_end_utc=self.bar_end_utc,
            exchange_local_date=self.exchange_local_date,
            exchange_local_time=self.exchange_local_time,
        )
        sig_dt = parse_utc_iso_strict(self.signal_timestamp_utc, "signal_timestamp_utc")
        if sig_dt != end_dt:
            raise ValueError("signal_timestamp_utc must equal bar_end_utc.")
        parse_utc_iso_strict(self.data_watermark_utc, "data_watermark_utc")
        if self.lifecycle_state == "forming" and self.action in ("BUY SETUP", "SELL SETUP"):
            raise ValueError("Unclosed 'forming' bar cannot emit BUY SETUP or SELL SETUP.")
        if self.lifecycle_state == "forming" and self.is_closed_bar_immutable:
            raise ValueError("Forming bar event cannot be marked closed-bar immutable.")
        if self.lifecycle_state != "forming" and not self.is_closed_bar_immutable:
            raise ValueError("Closed-bar event must be marked is_closed_bar_immutable=True.")
        if self.action == "SELL SETUP" and self.long_only_cash_mode and not self.informational_only:
            raise ValueError("SELL SETUP must be informational_only=True in long-only cash mode.")
        if not self.firewall_passed and self.action in ("BUY SETUP", "SELL SETUP"):
            raise ValueError("Firewall-blocked evaluation cannot emit BUY SETUP or SELL SETUP.")
        if not isinstance(self.confidence, ConfidenceAssessment):
            raise TypeError("confidence must be ConfidenceAssessment.")
        if not isinstance(self.explanation, SignalExplanation):
            raise TypeError("explanation must be SignalExplanation.")
        object.__setattr__(
            self, "reason_codes", _copy_tuple(self.reason_codes, str, "reason_codes")
        )
        object.__setattr__(
            self,
            "invalidation_conditions",
            _copy_tuple(
                self.invalidation_conditions, InvalidationCondition, "invalidation_conditions"
            ),
        )
        object.__setattr__(
            self,
            "input_features",
            _freeze_mapping(self.input_features, "input_features"),
        )
        expected_id = compute_signal_id(self.canonical_identity_payload())
        if self.signal_id != expected_id:
            raise ValueError(
                f"signal_id mismatch: expected {expected_id} from canonical payload, "
                f"got {self.signal_id}."
            )

    def canonical_identity_payload(self) -> dict[str, object]:
        """Return every immutable event attribute except ``signal_id`` for content addressing."""
        payload = self.to_dict()
        payload.pop("signal_id", None)
        return payload

    def to_dict(self) -> dict[str, object]:
        return {
            "signal_id": self.signal_id,
            "exchange": self.exchange,
            "segment": self.segment,
            "instrument_key": self.instrument_key,
            "trading_symbol": self.trading_symbol,
            "interval": self.interval,
            "bar_start_utc": self.bar_start_utc,
            "bar_end_utc": self.bar_end_utc,
            "signal_timestamp_utc": self.signal_timestamp_utc,
            "data_watermark_utc": self.data_watermark_utc,
            "exchange_local_date": self.exchange_local_date,
            "exchange_local_time": self.exchange_local_time,
            "action": self.action,
            "lifecycle_state": self.lifecycle_state,
            "informational_only": self.informational_only,
            "long_only_cash_mode": self.long_only_cash_mode,
            "is_closed_bar_immutable": self.is_closed_bar_immutable,
            "rule_id": self.rule_id,
            "rule_version": self.rule_version,
            "rule_approval_status": self.rule_approval_status,
            "signal_schema_version": self.signal_schema_version,
            "signal_engine_version": self.signal_engine_version,
            "firewall_policy_version": self.firewall_policy_version,
            "config_hash": self.config_hash,
            "firewall_passed": self.firewall_passed,
            "reason_codes": list(self.reason_codes),
            "input_features": _unfreeze_value(self.input_features),
            "invalidation_conditions": [c.to_dict() for c in self.invalidation_conditions],
            "expires_after_bars": self.expires_after_bars,
            "expires_after_bar_start_utc": self.expires_after_bar_start_utc,
            "confidence": self.confidence.to_dict(),
            "explanation": self.explanation.to_dict(),
            "input_dataset_fingerprint": self.input_dataset_fingerprint,
            "supersedes_signal_id": self.supersedes_signal_id,
            "active_setup_signal_id": self.active_setup_signal_id,
        }


def build_signal_record(
    *,
    exchange: str,
    segment: str,
    instrument_key: str,
    trading_symbol: str | None,
    interval: str,
    bar_start_utc: str,
    bar_end_utc: str,
    signal_timestamp_utc: str,
    data_watermark_utc: str,
    exchange_local_date: str,
    exchange_local_time: str,
    action: SignalAction,
    lifecycle_state: SignalLifecycleState,
    informational_only: bool,
    long_only_cash_mode: bool,
    is_closed_bar_immutable: bool,
    rule_id: str,
    rule_version: str,
    rule_approval_status: str,
    signal_schema_version: str,
    signal_engine_version: str,
    firewall_policy_version: str,
    config_hash: str,
    firewall_passed: bool,
    reason_codes: tuple[str, ...],
    input_features: Mapping[str, object],
    invalidation_conditions: tuple[InvalidationCondition, ...],
    expires_after_bars: int | None,
    expires_after_bar_start_utc: str | None,
    confidence: ConfidenceAssessment,
    explanation: SignalExplanation,
    input_dataset_fingerprint: str | None = None,
    supersedes_signal_id: str | None = None,
    active_setup_signal_id: str | None = None,
) -> SignalRecord:
    """Construct a content-addressed ``SignalRecord`` whose ``signal_id`` hashes all fields."""
    frozen_features = _freeze_mapping(input_features, "input_features")
    copied_reasons = _copy_tuple(reason_codes, str, "reason_codes")
    copied_invs = _copy_tuple(
        invalidation_conditions, InvalidationCondition, "invalidation_conditions"
    )
    identity_payload: dict[str, object] = {
        "exchange": exchange,
        "segment": segment,
        "instrument_key": instrument_key,
        "trading_symbol": trading_symbol,
        "interval": interval,
        "bar_start_utc": bar_start_utc,
        "bar_end_utc": bar_end_utc,
        "signal_timestamp_utc": signal_timestamp_utc,
        "data_watermark_utc": data_watermark_utc,
        "exchange_local_date": exchange_local_date,
        "exchange_local_time": exchange_local_time,
        "action": action,
        "lifecycle_state": lifecycle_state,
        "informational_only": informational_only,
        "long_only_cash_mode": long_only_cash_mode,
        "is_closed_bar_immutable": is_closed_bar_immutable,
        "rule_id": rule_id,
        "rule_version": rule_version,
        "rule_approval_status": rule_approval_status,
        "signal_schema_version": signal_schema_version,
        "signal_engine_version": signal_engine_version,
        "firewall_policy_version": firewall_policy_version,
        "config_hash": config_hash,
        "firewall_passed": firewall_passed,
        "reason_codes": list(copied_reasons),
        "input_features": _unfreeze_value(frozen_features),
        "invalidation_conditions": [c.to_dict() for c in copied_invs],
        "expires_after_bars": expires_after_bars,
        "expires_after_bar_start_utc": expires_after_bar_start_utc,
        "confidence": confidence.to_dict(),
        "explanation": explanation.to_dict(),
        "input_dataset_fingerprint": input_dataset_fingerprint,
        "supersedes_signal_id": supersedes_signal_id,
        "active_setup_signal_id": active_setup_signal_id,
    }
    return SignalRecord(
        signal_id=compute_signal_id(identity_payload),
        exchange=exchange,
        segment=segment,
        instrument_key=instrument_key,
        trading_symbol=trading_symbol,
        interval=interval,
        bar_start_utc=bar_start_utc,
        bar_end_utc=bar_end_utc,
        signal_timestamp_utc=signal_timestamp_utc,
        data_watermark_utc=data_watermark_utc,
        exchange_local_date=exchange_local_date,
        exchange_local_time=exchange_local_time,
        action=action,
        lifecycle_state=lifecycle_state,
        informational_only=informational_only,
        long_only_cash_mode=long_only_cash_mode,
        is_closed_bar_immutable=is_closed_bar_immutable,
        rule_id=rule_id,
        rule_version=rule_version,
        rule_approval_status=rule_approval_status,
        signal_schema_version=signal_schema_version,
        signal_engine_version=signal_engine_version,
        firewall_policy_version=firewall_policy_version,
        config_hash=config_hash,
        firewall_passed=firewall_passed,
        reason_codes=copied_reasons,
        input_features=frozen_features,
        invalidation_conditions=copied_invs,
        expires_after_bars=expires_after_bars,
        expires_after_bar_start_utc=expires_after_bar_start_utc,
        confidence=confidence,
        explanation=explanation,
        input_dataset_fingerprint=input_dataset_fingerprint,
        supersedes_signal_id=supersedes_signal_id,
        active_setup_signal_id=active_setup_signal_id,
    )


def compute_replay_digest(events: Sequence[SignalRecord]) -> str:
    """Compute a deterministic SHA-256 replay digest over canonical signal events."""
    hasher = hashlib.sha256(b"fuzzy-journey:signal-replay-v1\n")
    for event in events:
        line = json.dumps(
            event.to_dict(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
        hasher.update(line.encode("utf-8"))
        hasher.update(b"\n")
    return hasher.hexdigest()


@dataclass(frozen=True)
class SignalBatchSummary:
    """Auditable summary of a deterministic signal-engine replay batch."""

    instrument_key: str | None
    event_count: int
    action_counts: Mapping[str, int]
    lifecycle_counts: Mapping[str, int]
    firewall_blocked_count: int
    blocking_reason_counts: Mapping[str, int]
    replay_digest: str
    config_hash: str
    rule_id: str
    rule_version: str
    rule_approval_status: str
    signal_schema_version: str = SIGNAL_SCHEMA_VERSION
    signal_engine_version: str = SIGNAL_ENGINE_VERSION
    firewall_policy_version: str = FIREWALL_POLICY_VERSION

    def to_dict(self) -> dict[str, object]:
        return {
            "instrument_key": self.instrument_key,
            "event_count": self.event_count,
            "action_counts": dict(sorted(self.action_counts.items())),
            "lifecycle_counts": dict(sorted(self.lifecycle_counts.items())),
            "firewall_blocked_count": self.firewall_blocked_count,
            "blocking_reason_counts": dict(sorted(self.blocking_reason_counts.items())),
            "replay_digest": self.replay_digest,
            "config_hash": self.config_hash,
            "rule_id": self.rule_id,
            "rule_version": self.rule_version,
            "rule_approval_status": self.rule_approval_status,
            "signal_schema_version": self.signal_schema_version,
            "signal_engine_version": self.signal_engine_version,
            "firewall_policy_version": self.firewall_policy_version,
        }


@dataclass(frozen=True)
class SignalBatchResult:
    """Complete immutable output of a deterministic signal-engine batch."""

    events: tuple[SignalRecord, ...]
    summary: SignalBatchSummary

    def __post_init__(self) -> None:
        object.__setattr__(self, "events", _copy_tuple(self.events, SignalRecord, "events"))
