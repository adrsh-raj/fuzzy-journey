"""Typed price-basis, corporate-action event, and adjustment-manifest models.

Primary-source basis (audited 2027-01-01):
- Upstox Historical Candle Data V3 docs do NOT document whether or how candles
  are adjusted for corporate actions (zero mentions of corporate actions, splits,
  bonuses, dividends, or adjustments).
- Upstox Corporate Actions API (``GET /v2/fundamentals/:isin/corporate-actions``)
  exposes event metadata only (``name``, ``expiry_date``, ``amount``, ``ratio``,
  ``event_details``), not historical-candle adjustment factors or policies.
- Therefore raw Upstox candle series remain strictly ``UNCONFIRMED``. No factor
  is ever guessed from price gaps or unverified event metadata.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from enum import StrEnum
from types import MappingProxyType

CORPORATE_ACTION_MAPPING_VERSION = "1.0"
ADJUSTMENT_POLICY_VERSION = "1.0"
ADJUSTMENT_MANIFEST_SCHEMA_VERSION = "1.0"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class AdjustmentPolicyError(ValueError):
    """Raised when an adjustment cannot safely be computed (fail-closed)."""


class PriceBasis(StrEnum):
    """Explicit price-basis label distinguishing raw, provider, and derived series."""

    RAW_UNADJUSTED = "RAW_UNADJUSTED"
    PROVIDER_ADJUSTED = "PROVIDER_ADJUSTED"
    SPLIT_BONUS_ADJUSTED = "SPLIT_BONUS_ADJUSTED"
    DIVIDEND_ADJUSTED = "DIVIDEND_ADJUSTED"
    TOTAL_RETURN = "TOTAL_RETURN"
    UNCONFIRMED = "UNCONFIRMED"


_STATUS_TO_PRICE_BASIS: Mapping[str, PriceBasis] = MappingProxyType(
    {
        "raw_unadjusted": PriceBasis.RAW_UNADJUSTED,
        "RAW_UNADJUSTED": PriceBasis.RAW_UNADJUSTED,
        "provider_adjusted": PriceBasis.PROVIDER_ADJUSTED,
        "PROVIDER_ADJUSTED": PriceBasis.PROVIDER_ADJUSTED,
        "split_bonus_adjusted": PriceBasis.SPLIT_BONUS_ADJUSTED,
        "SPLIT_BONUS_ADJUSTED": PriceBasis.SPLIT_BONUS_ADJUSTED,
        "dividend_adjusted": PriceBasis.DIVIDEND_ADJUSTED,
        "DIVIDEND_ADJUSTED": PriceBasis.DIVIDEND_ADJUSTED,
        "total_return": PriceBasis.TOTAL_RETURN,
        "TOTAL_RETURN": PriceBasis.TOTAL_RETURN,
        "unconfirmed": PriceBasis.UNCONFIRMED,
        "UNCONFIRMED": PriceBasis.UNCONFIRMED,
    }
)


def resolve_price_basis(raw_status: str) -> PriceBasis:
    """Map a canonical status string to a strict :class:`PriceBasis` enum value."""
    if not isinstance(raw_status, str) or not raw_status.strip():
        raise AdjustmentPolicyError(f"Price basis status must be non-empty (got {raw_status!r}).")
    mapped = _STATUS_TO_PRICE_BASIS.get(raw_status.strip())
    if mapped is None:
        raise AdjustmentPolicyError(
            f"Unknown corporate-action price basis {raw_status!r}; expected one of "
            f"{sorted(member.value for member in PriceBasis)}."
        )
    return mapped


class CorporateActionType(StrEnum):
    """Distinct corporate-action event families (never collapsed into one type)."""

    STOCK_SPLIT = "stock_split"
    BONUS_ISSUE = "bonus_issue"
    RIGHTS_ISSUE = "rights_issue"
    CASH_DIVIDEND = "cash_dividend"
    SPECIAL_DIVIDEND = "special_dividend"
    MERGER = "merger"
    DEMERGER = "demerger"
    REVERSE_SPLIT = "reverse_split"
    IDENTITY_CHANGE = "identity_change"
    OTHER = "other"


class EventResolutionStatus(StrEnum):
    """Explicit processing status for every corporate-action event."""

    VERIFIED_SUPPORTED = "VERIFIED_SUPPORTED"
    UNSUPPORTED = "UNSUPPORTED"
    UNCONFIRMED = "UNCONFIRMED"
    CONFLICTING = "CONFLICTING"
    IDENTITY_MISMATCH = "IDENTITY_MISMATCH"
    EXCLUDED_POINT_IN_TIME = "EXCLUDED_POINT_IN_TIME"
    DUPLICATE_UNCHANGED = "DUPLICATE_UNCHANGED"


def _validate_utc_iso(raw: str, name: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        raise AdjustmentPolicyError(f"{name} must not be empty.")
    normalized = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise AdjustmentPolicyError(f"{name} is invalid ISO 8601: {raw!r}.") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise AdjustmentPolicyError(f"{name} must be timezone-aware UTC (+00:00).")
    return parsed.isoformat()


@dataclass(frozen=True)
class CorporateActionEvent:
    """Immutable corporate-action record preserving native classification & provenance."""

    event_id: str
    instrument_key: str
    isin: str
    source_native_type: str
    normalized_type: CorporateActionType
    ex_date: date | None
    source_name: str
    source_url: str
    source_sha256: str
    retrieved_at_utc: str
    mapping_rule_version: str = CORPORATE_ACTION_MAPPING_VERSION
    announcement_date: date | None = None
    record_date: date | None = None
    effective_date: date | None = None
    known_at_utc: str | None = None
    ratio_numerator: float | None = None
    ratio_denominator: float | None = None
    cash_amount: float | None = None
    currency: str | None = None
    verified: bool = False
    evidence_notes: str = ""

    def __post_init__(self) -> None:
        for fname in ("event_id", "instrument_key", "isin", "source_native_type", "source_name"):
            val = getattr(self, fname)
            if not isinstance(val, str) or not val.strip():
                raise AdjustmentPolicyError(f"CorporateActionEvent.{fname} must be non-empty.")
        if not isinstance(self.normalized_type, CorporateActionType):
            raise TypeError("normalized_type must be a CorporateActionType enum.")
        if not isinstance(self.verified, bool):
            raise TypeError("verified must be an actual bool.")
        if _SHA256_RE.fullmatch(self.source_sha256) is None:
            raise AdjustmentPolicyError(
                "CorporateActionEvent.source_sha256 must be a 64-char lowercase hex digest."
            )
        object.__setattr__(
            self,
            "retrieved_at_utc",
            _validate_utc_iso(self.retrieved_at_utc, "retrieved_at_utc"),
        )
        if self.known_at_utc is not None:
            object.__setattr__(
                self,
                "known_at_utc",
                _validate_utc_iso(self.known_at_utc, "known_at_utc"),
            )
        for fname in ("ratio_numerator", "ratio_denominator", "cash_amount"):
            val = getattr(self, fname)
            if val is not None and (
                isinstance(val, bool)
                or not isinstance(val, (int, float))
                or not math.isfinite(float(val))
                or float(val) <= 0.0
            ):
                raise AdjustmentPolicyError(f"{fname} must be a finite positive number or None.")

    def canonical_terms(self) -> tuple[object, ...]:
        """Return material terms used to distinguish duplicates from conflicts."""
        return (
            self.instrument_key,
            self.isin.upper(),
            self.normalized_type.value,
            self.ex_date.isoformat() if self.ex_date else None,
            self.effective_date.isoformat() if self.effective_date else None,
            float(self.ratio_numerator) if self.ratio_numerator is not None else None,
            float(self.ratio_denominator) if self.ratio_denominator is not None else None,
            float(self.cash_amount) if self.cash_amount is not None else None,
            self.currency,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "event_id": self.event_id,
            "instrument_key": self.instrument_key,
            "isin": self.isin,
            "source_native_type": self.source_native_type,
            "normalized_type": self.normalized_type.value,
            "mapping_rule_version": self.mapping_rule_version,
            "announcement_date": self.announcement_date.isoformat()
            if self.announcement_date
            else None,
            "ex_date": self.ex_date.isoformat() if self.ex_date else None,
            "record_date": self.record_date.isoformat() if self.record_date else None,
            "effective_date": self.effective_date.isoformat() if self.effective_date else None,
            "known_at_utc": self.known_at_utc,
            "retrieved_at_utc": self.retrieved_at_utc,
            "ratio_numerator": self.ratio_numerator,
            "ratio_denominator": self.ratio_denominator,
            "cash_amount": self.cash_amount,
            "currency": self.currency,
            "source_name": self.source_name,
            "source_url": self.source_url,
            "source_sha256": self.source_sha256,
            "verified": self.verified,
            "evidence_notes": self.evidence_notes,
        }


@dataclass(frozen=True)
class AdjustmentFactorEntry:
    """Explicit factor record for one event evaluated during adjustment generation."""

    event_id: str
    source_native_type: str
    normalized_type: str
    ex_date: str | None
    effective_date: str | None
    status: str
    price_multiplier: float | None
    volume_multiplier: float | None
    formula: str | None
    direction: str | None
    volume_treatment: str
    ratio_numerator: float | None
    ratio_denominator: float | None
    cash_amount: float | None
    source_url: str
    source_sha256: str
    retrieved_at_utc: str
    reason: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class AdjustmentManifest:
    """Versioned audit manifest describing a derived adjusted series.

    Note: a detached SHA-256 sidecar detects accidental or one-sided edits only;
    it is NOT a cryptographic digital signature or proof of authenticity.
    """

    schema_version: str
    adjustment_policy_version: str
    calculation_version: str
    created_at_utc: str
    instrument_key: str
    isin: str
    identity_mapping_notes: str
    source_raw_manifest_ref: str
    source_raw_series_sha256: str
    price_basis_before: str
    price_basis_after: str
    policy_mode: str  # "retrospective" | "point_in_time"
    as_of_utc: str | None
    status: str  # "APPLIED" | "NO_SUPPORTED_EVENTS" | "BLOCKED"
    events_evaluated: tuple[AdjustmentFactorEntry, ...]
    unresolved_assumptions: tuple[str, ...]
    integrity_note: str = (
        "SHA-256 checksums verify accidental/one-sided byte changes only and are NOT "
        "cryptographic digital signatures."
    )

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "adjustment_policy_version": self.adjustment_policy_version,
            "calculation_version": self.calculation_version,
            "created_at_utc": self.created_at_utc,
            "instrument_key": self.instrument_key,
            "isin": self.isin,
            "identity_mapping_notes": self.identity_mapping_notes,
            "source_raw_manifest_ref": self.source_raw_manifest_ref,
            "source_raw_series_sha256": self.source_raw_series_sha256,
            "price_basis_before": self.price_basis_before,
            "price_basis_after": self.price_basis_after,
            "policy_mode": self.policy_mode,
            "as_of_utc": self.as_of_utc,
            "status": self.status,
            "events_evaluated": [e.to_dict() for e in self.events_evaluated],
            "unresolved_assumptions": list(self.unresolved_assumptions),
            "integrity_note": self.integrity_note,
        }


@dataclass(frozen=True)
class AdjustedCandle:
    """Derived adjusted OHLCV bar kept strictly separate from raw ``CanonicalCandle``."""

    instrument_key: str
    bar_start_utc: str
    bar_end_utc: str
    exchange_local_date: str
    exchange_local_time: str
    session_class: str
    open: float
    high: float
    low: float
    close: float
    volume: float
    cumulative_price_factor: float
    cumulative_volume_factor: float
    price_basis: PriceBasis
    source_raw_sha256: str
    source_record_index: int
    adjustment_policy_version: str
    applied_event_ids: tuple[str, ...] = field(default=())

    def to_dict(self) -> dict[str, object]:
        return {
            "instrument_key": self.instrument_key,
            "bar_start_utc": self.bar_start_utc,
            "bar_end_utc": self.bar_end_utc,
            "exchange_local_date": self.exchange_local_date,
            "exchange_local_time": self.exchange_local_time,
            "session_class": self.session_class,
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "volume": self.volume,
            "cumulative_price_factor": self.cumulative_price_factor,
            "cumulative_volume_factor": self.cumulative_volume_factor,
            "price_basis": self.price_basis.value,
            "source_raw_sha256": self.source_raw_sha256,
            "source_record_index": self.source_record_index,
            "adjustment_policy_version": self.adjustment_policy_version,
            "applied_event_ids": list(self.applied_event_ids),
        }


@dataclass(frozen=True)
class AdjustedSeriesResult:
    """Derived adjusted bars paired with their versioned ``AdjustmentManifest``."""

    candles: tuple[AdjustedCandle, ...]
    manifest: AdjustmentManifest
