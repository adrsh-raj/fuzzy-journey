"""Mandatory fail-closed data-quality firewall for Phase 4 signals.

Every bar evaluation passes through this firewall before any directional setup
logic can run. Any incomplete, stale, quarantined, corrupt, ambiguous, unconfirmed,
non-member, or provenance-unresolved input produces machine-readable blocking codes
so the engine emits ``NO TRADE`` rather than guessing or filling missing data.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from fuzzy_journey.data.validation.schedules import CAS_INITIAL_EFFECTIVE_DATE
from fuzzy_journey.features.models import FeatureRecord
from fuzzy_journey.signals.config import SignalRuleConfig
from fuzzy_journey.signals.models import (
    DataQualityContext,
    parse_utc_iso_strict,
    validate_five_minute_bar_contract,
)

_CORRUPT_QUALITY_FLAGS = frozenset(
    {
        "INVALID_PRICE",
        "HIGH_BELOW_LOW",
        "HIGH_BELOW_OPEN_CLOSE",
        "LOW_ABOVE_OPEN_CLOSE",
        "INVALID_VOLUME",
        "INVALID_OPEN_INTEREST",
        "OFF_INTERVAL_BOUNDARY",
        "MISSING_TIMEZONE",
        "UNPARSEABLE_TIMESTAMP",
        "SOURCE_VALUE_CONFLICT",
        "IN_BATCH_DUPLICATE_CONFLICT",
        "CORRUPT_ROW",
        "QUARANTINED",
        "BAR_ON_CLOSED_CALENDAR_DATE",
        "OUT_OF_REQUEST_RANGE",
    }
)


@dataclass(frozen=True)
class FirewallResult:
    """Deterministic firewall verdict and sorted blocking reason codes."""

    passed: bool
    blocking_codes: tuple[str, ...]
    staleness_seconds: float | None

    @property
    def summary(self) -> str:
        if self.passed:
            return "PASS: all mandatory Phase 4 data-quality firewall checks succeeded."
        return f"BLOCKED ({len(self.blocking_codes)}): {', '.join(self.blocking_codes)}"


def evaluate_data_quality_firewall(
    record: FeatureRecord,
    dq_context: DataQualityContext,
    config: SignalRuleConfig,
) -> FirewallResult:
    """Evaluate all mandatory fail-closed data-quality gates for one feature bar."""
    validate_five_minute_bar_contract(
        interval=record.interval,
        bar_start_utc=record.bar_start_utc,
        bar_end_utc=record.bar_end_utc,
        available_at_utc=record.available_at_utc,
        exchange_local_date=record.exchange_local_date,
        exchange_local_time=record.exchange_local_time,
    )
    codes: set[str] = set()
    staleness: float | None = None

    # 1. Data-truth gate status (explicit upstream dataset gate).
    if config.require_data_truth_pass and dq_context.data_truth_gate_status != "PASS":
        codes.add(f"DQ_DATA_TRUTH_GATE_{dq_context.data_truth_gate_status}")

    # 2. Completed-bar & staleness / watermark checks.
    try:
        bar_end = parse_utc_iso_strict(record.bar_end_utc, "record.bar_end_utc")
        watermark = parse_utc_iso_strict(
            dq_context.evaluation_as_of_utc, "dq_context.evaluation_as_of_utc"
        )
        staleness = (watermark - bar_end).total_seconds()
        if watermark < bar_end:
            codes.add("DQ_BAR_NOT_COMPLETED_FORMING")
        elif staleness > float(config.max_data_staleness_seconds):
            codes.add("DQ_MARKET_DATA_STALE")
    except ValueError:
        codes.add("DQ_WATERMARK_INVALID")

    # 3. Session class, calendar verification, & schedule ambiguity.
    if record.session_class != "continuous":
        codes.add("DQ_NON_CONTINUOUS_SESSION")
    if dq_context.session_schedule_ambiguous:
        codes.add("DQ_SESSION_SCHEDULE_AMBIGUOUS")
    if config.require_calendar_validated:
        if dq_context.calendar_status == "UNKNOWN":
            codes.add("DQ_CALENDAR_UNKNOWN")
        elif dq_context.calendar_status == "PARTIAL":
            codes.add("DQ_CALENDAR_PARTIAL_NOT_VERIFIED")
        if record.calendar_validation_status != "VALIDATED":
            codes.add("DQ_CALENDAR_NOT_VALIDATED")

    # Post-CAS per-date eligibility check.
    if config.require_cas_assessed_when_post_cas:
        bar_day = date.fromisoformat(record.exchange_local_date)
        if bar_day >= CAS_INITIAL_EFFECTIVE_DATE and (
            record.historical_cas_eligibility_status == "NOT_ASSESSED"
            or not dq_context.cas_policy_confirmed
        ):
            codes.add("DQ_CAS_ELIGIBILITY_UNCONFIRMED")

    # 4. Incomplete / missing expected bars & intraday gaps.
    if config.require_complete_session_so_far:
        if dq_context.expected_session_complete_so_far is None:
            codes.add("DQ_EXPECTED_COMPLETENESS_NOT_ASSESSED")
        elif not dq_context.expected_session_complete_so_far:
            codes.add("DQ_SESSION_INCOMPLETE_SO_FAR")
        if record.vwap_session_completeness_so_far != "COMPLETE_SO_FAR":
            codes.add("DQ_VWAP_SESSION_PARTIAL_SO_FAR")
        if record.vwap_session_missing_slots_so_far > 0:
            codes.add("DQ_MISSING_EXPECTED_SLOTS_SO_FAR")
    if config.block_on_preceding_intraday_gap and record.preceding_intraday_gap:
        codes.add("DQ_INTRADAY_GAP_PRECEDING")
    if config.block_on_vwap_opening_gap and record.vwap_session_opening_gap:
        codes.add("DQ_VWAP_OPENING_GAP")

    # 5. Burn-in readiness.
    if config.require_burn_in_ready and not record.burn_in_ready:
        codes.add("DQ_BURN_IN_INCOMPLETE")

    # 6. Quarantined or corrupt observations.
    if dq_context.quarantined_or_corrupt_detected:
        codes.add("DQ_QUARANTINED_OR_CORRUPT_INPUT")
    if any(flag in _CORRUPT_QUALITY_FLAGS for flag in record.input_quality_flags):
        codes.add("DQ_INPUT_QUALITY_FLAG_CORRUPT")

    # 7. Corporate-action / price-basis confirmation.
    if dq_context.has_unhandled_corporate_action:
        codes.add("DQ_UNHANDLED_CORPORATE_ACTION")
    if config.require_price_basis_confirmed:
        if record.price_basis == "UNCONFIRMED":
            codes.add("DQ_PRICE_BASIS_UNCONFIRMED")
        elif record.price_basis not in config.allowed_price_bases:
            codes.add("DQ_PRICE_BASIS_DISALLOWED")
        if record.corporate_action_adjustment_status.strip().lower() in {
            "unconfirmed",
            "unknown",
            "",
        }:
            codes.add("DQ_CORP_ACTION_STATUS_UNCONFIRMED")

    # 8. Instrument membership & source provenance.
    if config.require_index_membership and dq_context.membership_verified_in_index is not True:
        codes.add("DQ_MEMBERSHIP_NOT_VERIFIED")
    if config.require_provenance_verified and dq_context.provenance_verified is not True:
        codes.add("DQ_PROVENANCE_UNRESOLVED")

    # 9. Caller-supplied extra blocking reasons.
    codes.update(dq_context.extra_blocking_codes)

    ordered = tuple(sorted(codes))
    return FirewallResult(passed=not ordered, blocking_codes=ordered, staleness_seconds=staleness)
