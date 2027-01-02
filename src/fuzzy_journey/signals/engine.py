"""Deterministic, strictly causal, atomic Phase 4 rule-based signal engine.

Key guarantees:
- Transparent configurable rules only (zero ML, zero broker/order execution).
- Strict 5-minute bar contract (interval, 300s duration, UTC grid, IST date/time).
- Mandatory fail-closed data-quality firewall runs BEFORE every rule evaluation.
- Outputs ``BUY SETUP``, ``SELL SETUP`` (informational only in cash long-only mode),
  ``WAIT``, or ``NO TRADE``.
- Coherent single-active-setup lifecycle with explicit same-direction continuation
  deduplication (never silently replaces an active setup or orphans prior records).
- Complete content-addressed ``signal_id`` hashing every immutable event field.
- ``confidence.value`` is always ``None`` with ``calibration_status='NOT_CALIBRATED'``
  until an independent calibration artifact is explicitly supplied.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from fuzzy_journey.features.models import FeatureRecord
from fuzzy_journey.signals.config import (
    FIREWALL_POLICY_VERSION,
    SIGNAL_ENGINE_VERSION,
    SIGNAL_SCHEMA_VERSION,
    SignalRuleConfig,
    default_draft_rule_config,
)
from fuzzy_journey.signals.firewall import evaluate_data_quality_firewall
from fuzzy_journey.signals.models import (
    REQUIRED_BAR_DURATION,
    ConfidenceAssessment,
    DataQualityContext,
    InvalidationCondition,
    SignalAction,
    SignalBatchResult,
    SignalBatchSummary,
    SignalExplanation,
    SignalInputError,
    SignalLifecycleState,
    SignalRecord,
    build_signal_record,
    compute_replay_digest,
    parse_utc_iso_strict,
    validate_five_minute_bar_contract,
)


@dataclass(frozen=True)
class _ActiveSetup:
    signal_id: str
    action: SignalAction  # "BUY SETUP" | "SELL SETUP"
    opened_bar_index: int
    opened_bar_start_utc: str
    expires_after_bars: int
    check_ema_alignment: bool
    vwap_anchor: float | None
    rsi_min: float | None
    rsi_max: float | None


@dataclass(frozen=True)
class _CandidateEval:
    action: SignalAction
    reason_codes: tuple[str, ...]
    evaluated_conditions: tuple[str, ...]
    invalidation_conditions: tuple[InvalidationCondition, ...]
    summary_text: str
    invalidation_summary: str
    expires_after_bars: int | None
    expires_after_bar_start_utc: str | None


def _snapshot_features(record: FeatureRecord, close_price: float | None) -> dict[str, object]:
    return {
        "atr": record.atr,
        "atr_intraday": record.atr_intraday,
        "atr_normalized_ema_spread": record.atr_normalized_ema_spread,
        "burn_in_ready": record.burn_in_ready,
        "burn_in_status": record.burn_in_status,
        "calendar_validation_status": record.calendar_validation_status,
        "close_price": close_price,
        "corporate_action_adjustment_status": record.corporate_action_adjustment_status,
        "ema_alignment": record.ema_alignment,
        "ema_by_period": {str(k): v for k, v in sorted(record.ema_by_period.items())},
        "feature_config_hash": record.config_hash,
        "feature_engine_version": record.feature_engine_version,
        "feature_schema_version": record.feature_schema_version,
        "historical_cas_eligibility_status": record.historical_cas_eligibility_status,
        "input_quality_flags": list(record.input_quality_flags),
        "preceding_intraday_gap": record.preceding_intraday_gap,
        "price_basis": record.price_basis,
        "relative_volume_same_slot": record.relative_volume_same_slot,
        "rsi": record.rsi,
        "same_slot_diagnostic": record.same_slot_diagnostic,
        "same_slot_sample_count": record.same_slot_sample_count,
        "series_bar_count": record.series_bar_count,
        "series_input_digest": record.series_input_digest,
        "session_class": record.session_class,
        "session_schedule_id": record.session_schedule_id,
        "session_vwap_proxy": record.session_vwap_proxy,
        "source_raw_sha256": record.source_raw_sha256,
        "source_record_index": record.source_record_index,
        "volatility_regime_intraday": record.volatility_regime_intraday,
        "vwap_session_completeness_so_far": record.vwap_session_completeness_so_far,
        "vwap_session_missing_slots_so_far": record.vwap_session_missing_slots_so_far,
        "vwap_session_opening_gap": record.vwap_session_opening_gap,
    }


class SignalEngine:
    """Atomic, strictly causal Phase 4 rule-based signal engine (in-memory accumulator).

    Durable append-only audit storage is provided separately by
    :class:`fuzzy_journey.signals.store.SQLiteSignalStore` so the engine stays
    pure and decoupled from I/O.
    """

    def __init__(self, config: SignalRuleConfig | None = None) -> None:
        self._config = config if config is not None else default_draft_rule_config()
        if not isinstance(self._config, SignalRuleConfig):
            raise TypeError("config must be a SignalRuleConfig instance or None.")
        self._instrument_key: str | None = None
        self._last_bar_start_utc: str | None = None
        self._closed_bar_index: int = 0
        self._active_setup: _ActiveSetup | None = None
        self._events: tuple[SignalRecord, ...] = ()

    @property
    def config(self) -> SignalRuleConfig:
        return self._config

    @property
    def events(self) -> tuple[SignalRecord, ...]:
        """Immutable append-only in-memory ledger of all emitted records."""
        return self._events

    @property
    def active_setup_signal_id(self) -> str | None:
        return self._active_setup.signal_id if self._active_setup is not None else None

    def _build_record(
        self,
        *,
        record: FeatureRecord,
        dq_context: DataQualityContext,
        action: SignalAction,
        lifecycle_state: SignalLifecycleState,
        firewall_passed: bool,
        reason_codes: tuple[str, ...],
        evaluated_conditions: tuple[str, ...],
        blocking_codes: tuple[str, ...],
        invalidation_conditions: tuple[InvalidationCondition, ...],
        summary_text: str,
        dq_summary: str,
        invalidation_summary: str,
        expires_after_bars: int | None,
        expires_after_bar_start_utc: str | None,
        close_price: float | None,
        supersedes_signal_id: str | None = None,
        active_setup_signal_id: str | None = None,
    ) -> SignalRecord:
        informational_only = action == "SELL SETUP"
        return build_signal_record(
            exchange=record.exchange,
            segment=record.segment,
            instrument_key=record.instrument_key,
            trading_symbol=record.trading_symbol,
            interval=record.interval,
            bar_start_utc=record.bar_start_utc,
            bar_end_utc=record.bar_end_utc,
            signal_timestamp_utc=record.bar_end_utc,
            data_watermark_utc=dq_context.evaluation_as_of_utc,
            exchange_local_date=record.exchange_local_date,
            exchange_local_time=record.exchange_local_time,
            action=action,
            lifecycle_state=lifecycle_state,
            informational_only=informational_only,
            long_only_cash_mode=self._config.long_only_cash_mode,
            is_closed_bar_immutable=lifecycle_state != "forming",
            rule_id=self._config.rule_id,
            rule_version=self._config.rule_version,
            rule_approval_status=self._config.approval_status,
            signal_schema_version=SIGNAL_SCHEMA_VERSION,
            signal_engine_version=SIGNAL_ENGINE_VERSION,
            firewall_policy_version=FIREWALL_POLICY_VERSION,
            config_hash=self._config.config_hash,
            firewall_passed=firewall_passed,
            reason_codes=tuple(sorted(set(reason_codes))),
            input_features=_snapshot_features(record, close_price),
            invalidation_conditions=invalidation_conditions,
            expires_after_bars=expires_after_bars,
            expires_after_bar_start_utc=expires_after_bar_start_utc,
            confidence=ConfidenceAssessment(),
            explanation=SignalExplanation(
                summary=summary_text,
                data_quality_summary=dq_summary,
                evaluated_conditions=evaluated_conditions,
                blocking_reason_codes=blocking_codes,
                invalidation_summary=invalidation_summary,
            ),
            input_dataset_fingerprint=dq_context.input_dataset_fingerprint,
            supersedes_signal_id=supersedes_signal_id,
            active_setup_signal_id=active_setup_signal_id,
        )

    def _evaluate_candidate(
        self,
        *,
        record: FeatureRecord,
        bar_start_dt_iso: str,
        close_f: float | None,
        firewall_passed: bool,
        firewall_blocking_codes: tuple[str, ...],
    ) -> _CandidateEval:
        bar_start_dt = parse_utc_iso_strict(bar_start_dt_iso, "record.bar_start_utc")
        if not firewall_passed:
            return _CandidateEval(
                action="NO TRADE",
                reason_codes=firewall_blocking_codes,
                evaluated_conditions=(),
                invalidation_conditions=(),
                summary_text=(
                    f"Suppressed by data-quality firewall: {', '.join(firewall_blocking_codes)}."
                ),
                invalidation_summary="N/A (suppressed by data-quality firewall).",
                expires_after_bars=None,
                expires_after_bar_start_utc=None,
            )
        if not self._config.enabled or self._config.approval_status != "APPROVED_FOR_RESEARCH":
            return _CandidateEval(
                action="NO TRADE",
                reason_codes=("RULE_CONFIG_UNAPPROVED_DISABLED",),
                evaluated_conditions=(
                    f"enabled={self._config.enabled}, "
                    f"approval_status={self._config.approval_status}",
                ),
                invalidation_conditions=(),
                summary_text=(
                    "Rule configuration is disabled/unapproved "
                    "(DRAFT_UNAPPROVED); no setup emitted."
                ),
                invalidation_summary="N/A (rule configuration disabled).",
                expires_after_bars=None,
                expires_after_bar_start_utc=None,
            )
        if not self._config.has_complete_thresholds:
            return _CandidateEval(
                action="NO TRADE",
                reason_codes=("RULE_THRESHOLDS_UNSPECIFIED",),
                evaluated_conditions=(),
                invalidation_conditions=(),
                summary_text="Rule thresholds are unspecified; refusing to invent thresholds.",
                invalidation_summary="N/A (missing explicit thresholds).",
                expires_after_bars=None,
                expires_after_bar_start_utc=None,
            )

        required_pairs: list[tuple[str, object]] = [
            ("rsi", record.rsi),
            ("atr_normalized_ema_spread", record.atr_normalized_ema_spread),
            ("relative_volume_same_slot", record.relative_volume_same_slot),
        ]
        if self._config.require_ema_alignment:
            required_pairs.append(("ema_alignment", record.ema_alignment))
        if self._config.require_price_vs_vwap_proxy:
            required_pairs.append(("session_vwap_proxy", record.session_vwap_proxy))
            required_pairs.append(("close_price", close_f))
        missing_ind = [name for name, val in required_pairs if val is None]
        if missing_ind:
            return _CandidateEval(
                action="WAIT",
                reason_codes=("INDICATOR_VALUE_UNAVAILABLE",),
                evaluated_conditions=(f"missing_inputs={','.join(missing_ind)}",),
                invalidation_conditions=(),
                summary_text=f"WAIT: required inputs unavailable ({', '.join(missing_ind)}).",
                invalidation_summary="N/A (no setup emitted).",
                expires_after_bars=None,
                expires_after_bar_start_utc=None,
            )

        rsi_val = record.rsi
        spread_val = record.atr_normalized_ema_spread
        rvol_val = record.relative_volume_same_slot
        rsi_long_min = self._config.rsi_long_min
        rsi_long_max = self._config.rsi_long_max
        rsi_short_min = self._config.rsi_short_min
        rsi_short_max = self._config.rsi_short_max
        min_spread = self._config.min_abs_atr_norm_ema_spread
        min_rvol = self._config.min_relative_volume_same_slot
        if (
            rsi_val is None
            or spread_val is None
            or rvol_val is None
            or rsi_long_min is None
            or rsi_long_max is None
            or rsi_short_min is None
            or rsi_short_max is None
            or min_spread is None
            or min_rvol is None
        ):
            raise SignalInputError("Invariant violation: validated indicator or threshold is None.")

        vwap_proxy = record.session_vwap_proxy
        if self._config.require_price_vs_vwap_proxy and (vwap_proxy is None or close_f is None):
            raise SignalInputError("Invariant violation: required VWAP proxy or close is None.")

        rvol_ok = rvol_val >= min_rvol
        long_align = (not self._config.require_ema_alignment) or record.ema_alignment == "UP"
        short_align = (not self._config.require_ema_alignment) or record.ema_alignment == "DOWN"
        long_rsi = rsi_long_min <= rsi_val <= rsi_long_max
        short_rsi = rsi_short_min <= rsi_val <= rsi_short_max
        long_spread = spread_val >= min_spread
        short_spread = spread_val <= -min_spread
        long_vwap = (
            True
            if (not self._config.require_price_vs_vwap_proxy)
            else (close_f is not None and vwap_proxy is not None and close_f >= vwap_proxy)
        )
        short_vwap = (
            True
            if (not self._config.require_price_vs_vwap_proxy)
            else (close_f is not None and vwap_proxy is not None and close_f <= vwap_proxy)
        )

        eval_conds = (
            f"rvol_same_slot={rvol_val:.4f} >= {min_rvol}: {rvol_ok}",
            (
                f"ema_alignment={record.ema_alignment} "
                f"(required={self._config.require_ema_alignment}, "
                f"long_ok={long_align}, short_ok={short_align})"
            ),
            f"rsi={rsi_val:.4f} (long_ok={long_rsi}, short_ok={short_rsi})",
            (
                f"atr_norm_ema_spread={spread_val:.4f} "
                f"(long_ok={long_spread}, short_ok={short_spread})"
            ),
            (
                f"price_vs_vwap_proxy (required={self._config.require_price_vs_vwap_proxy}, "
                f"long_ok={long_vwap}, short_ok={short_vwap})"
            ),
        )

        if rvol_ok and long_align and long_rsi and long_spread and long_vwap:
            reasons: list[str] = [
                "RULE_RSI_IN_LONG_BAND",
                "RULE_EMA_SPREAD_POSITIVE",
                "RULE_SAME_SLOT_RVOL_CONFIRMED",
            ]
            invs: list[InvalidationCondition] = []
            summary_parts: list[str] = []
            if self._config.require_ema_alignment:
                reasons.append("RULE_EMA_ALIGNED_UP")
                invs.append(
                    InvalidationCondition(
                        code="PRIOR_SETUP_INVALIDATED_EMA_ALIGNMENT",
                        metric="ema_alignment",
                        operator="!=",
                        threshold="UP",
                        description="Trend alignment no longer UP.",
                    )
                )
                summary_parts.append("EMA!=UP")
            if self._config.require_price_vs_vwap_proxy and vwap_proxy is not None:
                reasons.append("RULE_PRICE_AT_OR_ABOVE_VWAP_PROXY")
                invs.append(
                    InvalidationCondition(
                        code="PRIOR_SETUP_INVALIDATED_BELOW_VWAP_PROXY",
                        metric="close_price",
                        operator="<",
                        threshold=f"{vwap_proxy:.4f}",
                        description="Completed bar close drops below setup session VWAP proxy.",
                    )
                )
                summary_parts.append(f"close<{vwap_proxy:.4f}")
            invs.append(
                InvalidationCondition(
                    code="PRIOR_SETUP_INVALIDATED_RSI_BREACH",
                    metric="rsi",
                    operator="<",
                    threshold=f"{rsi_long_min}",
                    description="RSI drops below configured long floor.",
                )
            )
            summary_parts.append(f"RSI<{rsi_long_min}")
            exp_bars = self._config.expiry_bars
            exp_utc = (bar_start_dt + REQUIRED_BAR_DURATION * exp_bars).isoformat()
            return _CandidateEval(
                action="BUY SETUP",
                reason_codes=tuple(reasons),
                evaluated_conditions=eval_conds,
                invalidation_conditions=tuple(invs),
                summary_text=(
                    f"Confirmed BUY SETUP on {record.trading_symbol or record.instrument_key} "
                    f"at {record.exchange_local_date} {record.exchange_local_time} IST."
                ),
                invalidation_summary=(
                    f"Invalidated on {', '.join(summary_parts)}, "
                    f"opposite setup, DQ failure, or expiry after {exp_bars} completed bars."
                ),
                expires_after_bars=exp_bars,
                expires_after_bar_start_utc=exp_utc,
            )

        if (
            self._config.allow_sell_setup_informational
            and rvol_ok
            and short_align
            and short_rsi
            and short_spread
            and short_vwap
        ):
            reasons = [
                "RULE_RSI_IN_SHORT_BAND",
                "RULE_EMA_SPREAD_NEGATIVE",
                "RULE_SAME_SLOT_RVOL_CONFIRMED",
                "SELL_SETUP_INFORMATIONAL_ONLY",
            ]
            invs = []
            summary_parts = []
            if self._config.require_ema_alignment:
                reasons.append("RULE_EMA_ALIGNED_DOWN")
                invs.append(
                    InvalidationCondition(
                        code="PRIOR_SETUP_INVALIDATED_EMA_ALIGNMENT",
                        metric="ema_alignment",
                        operator="!=",
                        threshold="DOWN",
                        description="Trend alignment no longer DOWN.",
                    )
                )
                summary_parts.append("EMA!=DOWN")
            if self._config.require_price_vs_vwap_proxy and vwap_proxy is not None:
                reasons.append("RULE_PRICE_AT_OR_BELOW_VWAP_PROXY")
                invs.append(
                    InvalidationCondition(
                        code="PRIOR_SETUP_INVALIDATED_ABOVE_VWAP_PROXY",
                        metric="close_price",
                        operator=">",
                        threshold=f"{vwap_proxy:.4f}",
                        description="Completed bar close rises above setup session VWAP proxy.",
                    )
                )
                summary_parts.append(f"close>{vwap_proxy:.4f}")
            invs.append(
                InvalidationCondition(
                    code="PRIOR_SETUP_INVALIDATED_RSI_BREACH",
                    metric="rsi",
                    operator=">",
                    threshold=f"{rsi_short_max}",
                    description="RSI rises above configured short ceiling.",
                )
            )
            summary_parts.append(f"RSI>{rsi_short_max}")
            exp_bars = self._config.expiry_bars
            exp_utc = (bar_start_dt + REQUIRED_BAR_DURATION * exp_bars).isoformat()
            return _CandidateEval(
                action="SELL SETUP",
                reason_codes=tuple(reasons),
                evaluated_conditions=eval_conds,
                invalidation_conditions=tuple(invs),
                summary_text=(
                    f"Confirmed informational-only SELL SETUP on "
                    f"{record.trading_symbol or record.instrument_key} "
                    f"at {record.exchange_local_date} {record.exchange_local_time} IST."
                ),
                invalidation_summary=(
                    f"Invalidated on {', '.join(summary_parts)}, "
                    f"opposite setup, DQ failure, or expiry after {exp_bars} completed bars."
                ),
                expires_after_bars=exp_bars,
                expires_after_bar_start_utc=exp_utc,
            )

        return _CandidateEval(
            action="WAIT",
            reason_codes=("RULE_CONDITIONS_NOT_MET",),
            evaluated_conditions=eval_conds,
            invalidation_conditions=(),
            summary_text="WAIT: data-quality checks passed, rule conditions not satisfied.",
            invalidation_summary="N/A (no setup emitted).",
            expires_after_bars=None,
            expires_after_bar_start_utc=None,
        )

    def _check_prior_setup_lifecycle(
        self,
        *,
        active: _ActiveSetup,
        bar_idx: int,
        record: FeatureRecord,
        close_price: float | None,
        firewall_passed: bool,
        candidate_action: SignalAction,
    ) -> tuple[SignalLifecycleState | None, tuple[str, ...], str]:
        if not firewall_passed:
            return (
                "invalidated",
                ("PRIOR_SETUP_INVALIDATED_DQ_FIREWALL",),
                "Prior setup invalidated because current bar failed data-quality firewall.",
            )
        if active.action == "BUY SETUP":
            if (
                active.check_ema_alignment
                and record.ema_alignment is not None
                and record.ema_alignment != "UP"
            ):
                return (
                    "invalidated",
                    ("PRIOR_SETUP_INVALIDATED_EMA_ALIGNMENT",),
                    f"BUY SETUP invalidated: ema_alignment={record.ema_alignment!r} != 'UP'.",
                )
            if (
                close_price is not None
                and active.vwap_anchor is not None
                and close_price < active.vwap_anchor
            ):
                return (
                    "invalidated",
                    ("PRIOR_SETUP_INVALIDATED_BELOW_VWAP_PROXY",),
                    f"BUY SETUP invalidated: close {close_price} "
                    f"< vwap_anchor {active.vwap_anchor}.",
                )
            if (
                record.rsi is not None
                and active.rsi_min is not None
                and record.rsi < active.rsi_min
            ):
                return (
                    "invalidated",
                    ("PRIOR_SETUP_INVALIDATED_RSI_BREACH",),
                    f"BUY SETUP invalidated: rsi {record.rsi} < rsi_long_min {active.rsi_min}.",
                )
        elif active.action == "SELL SETUP":
            if (
                active.check_ema_alignment
                and record.ema_alignment is not None
                and record.ema_alignment != "DOWN"
            ):
                return (
                    "invalidated",
                    ("PRIOR_SETUP_INVALIDATED_EMA_ALIGNMENT",),
                    f"SELL SETUP invalidated: ema_alignment={record.ema_alignment!r} != 'DOWN'.",
                )
            if (
                close_price is not None
                and active.vwap_anchor is not None
                and close_price > active.vwap_anchor
            ):
                return (
                    "invalidated",
                    ("PRIOR_SETUP_INVALIDATED_ABOVE_VWAP_PROXY",),
                    f"SELL SETUP invalidated: close {close_price} "
                    f"> vwap_anchor {active.vwap_anchor}.",
                )
            if (
                record.rsi is not None
                and active.rsi_max is not None
                and record.rsi > active.rsi_max
            ):
                return (
                    "invalidated",
                    ("PRIOR_SETUP_INVALIDATED_RSI_BREACH",),
                    f"SELL SETUP invalidated: rsi {record.rsi} > rsi_short_max {active.rsi_max}.",
                )
        if candidate_action in ("BUY SETUP", "SELL SETUP") and candidate_action != active.action:
            return (
                "invalidated",
                ("PRIOR_SETUP_INVALIDATED_OPPOSITE_SETUP",),
                f"Prior {active.action} invalidated by opposite {candidate_action}.",
            )
        if bar_idx - active.opened_bar_index >= active.expires_after_bars:
            return (
                "expired",
                ("PRIOR_SETUP_EXPIRED",),
                f"Prior {active.action} expired after {active.expires_after_bars} completed bars.",
            )
        return None, (), ""

    def evaluate_bar(
        self,
        record: FeatureRecord,
        dq_context: DataQualityContext,
        *,
        bar_is_closed: bool = True,
        close_price: float | None = None,
    ) -> SignalRecord:
        """Evaluate one causal 5-minute feature bar atomically.

        - When ``bar_is_closed=False``, emits a non-immutable ``forming`` record
          (strictly ``WAIT`` or ``NO TRADE``) without mutating closed-bar state.
        - When ``bar_is_closed=True``, resolves any prior active setup lifecycle
          transition (or explicit same-direction continuation deduplication) plus the
          new immutable closed-bar record, and commits atomically.
        """
        if not isinstance(record, FeatureRecord):
            raise TypeError(f"record must be FeatureRecord (got {type(record).__name__}).")
        if not isinstance(dq_context, DataQualityContext):
            raise TypeError(
                f"dq_context must be DataQualityContext (got {type(dq_context).__name__})."
            )
        if not isinstance(bar_is_closed, bool):
            raise TypeError("bar_is_closed must be an actual bool.")
        close_f: float | None = None
        if close_price is not None:
            if isinstance(close_price, bool) or not isinstance(close_price, (int, float)):
                raise SignalInputError(
                    f"close_price must be a finite positive number or None (got {close_price!r})."
                )
            parsed_close = float(close_price)
            if not math.isfinite(parsed_close) or parsed_close <= 0.0:
                raise SignalInputError(
                    f"close_price must be a finite positive number or None (got {close_price!r})."
                )
            close_f = parsed_close

        bar_start_dt, _ = validate_five_minute_bar_contract(
            interval=record.interval,
            bar_start_utc=record.bar_start_utc,
            bar_end_utc=record.bar_end_utc,
            available_at_utc=record.available_at_utc,
            exchange_local_date=record.exchange_local_date,
            exchange_local_time=record.exchange_local_time,
        )

        if self._instrument_key is not None and record.instrument_key != self._instrument_key:
            raise SignalInputError(
                f"Single-instrument engine expected {self._instrument_key!r}, "
                f"got {record.instrument_key!r}."
            )
        if self._last_bar_start_utc is not None:
            prev_dt = parse_utc_iso_strict(self._last_bar_start_utc, "last_bar_start_utc")
            if bar_start_dt <= prev_dt:
                raise SignalInputError(
                    f"Non-monotonic or duplicate bar_start_utc: {record.bar_start_utc!r} "
                    f"<= {self._last_bar_start_utc!r}."
                )

        fw = evaluate_data_quality_firewall(record, dq_context, self._config)

        # Unclosed / forming bar: never emit BUY/SELL SETUP and never mutate closed-bar state.
        if not bar_is_closed:
            forming_action: SignalAction = "NO TRADE" if not fw.passed else "WAIT"
            forming_codes = ("BAR_STILL_FORMING_WAIT", *fw.blocking_codes)
            return self._build_record(
                record=record,
                dq_context=dq_context,
                action=forming_action,
                lifecycle_state="forming",
                firewall_passed=fw.passed,
                reason_codes=forming_codes,
                evaluated_conditions=("bar_is_closed=False (signals restricted to closed bars)",),
                blocking_codes=fw.blocking_codes,
                invalidation_conditions=(),
                summary_text=(
                    f"Forming bar {record.bar_start_utc}: "
                    "directional setups suppressed until bar close."
                ),
                dq_summary=fw.summary,
                invalidation_summary="N/A (forming bar).",
                expires_after_bars=None,
                expires_after_bar_start_utc=None,
                close_price=close_f,
                active_setup_signal_id=(
                    self._active_setup.signal_id if self._active_setup is not None else None
                ),
            )

        next_bar_idx = self._closed_bar_index + 1
        staged_events: list[SignalRecord] = []
        prior_active = self._active_setup
        next_active = prior_active

        # Compute candidate evaluation before closing or deduplicating any active setup.
        candidate = self._evaluate_candidate(
            record=record,
            bar_start_dt_iso=record.bar_start_utc,
            close_f=close_f,
            firewall_passed=fw.passed,
            firewall_blocking_codes=fw.blocking_codes,
        )

        if prior_active is not None:
            trans_state, trans_codes, trans_summary = self._check_prior_setup_lifecycle(
                active=prior_active,
                bar_idx=next_bar_idx,
                record=record,
                close_price=close_f,
                firewall_passed=fw.passed,
                candidate_action=candidate.action,
            )
            if trans_state is not None:
                trans_action: SignalAction = "NO TRADE" if not fw.passed else "WAIT"
                staged_events.append(
                    self._build_record(
                        record=record,
                        dq_context=dq_context,
                        action=trans_action,
                        lifecycle_state=trans_state,
                        firewall_passed=fw.passed,
                        reason_codes=trans_codes + fw.blocking_codes,
                        evaluated_conditions=(trans_summary,),
                        blocking_codes=fw.blocking_codes,
                        invalidation_conditions=(),
                        summary_text=trans_summary,
                        dq_summary=fw.summary,
                        invalidation_summary=f"Lifecycle closed as {trans_state}.",
                        expires_after_bars=None,
                        expires_after_bar_start_utc=None,
                        close_price=close_f,
                        supersedes_signal_id=prior_active.signal_id,
                    )
                )
                next_active = None

        # Explicit same-direction continuation / deduplication (never silently replace active!).
        if next_active is not None and candidate.action == next_active.action:
            primary = self._build_record(
                record=record,
                dq_context=dq_context,
                action="WAIT",
                lifecycle_state="confirmed",
                firewall_passed=fw.passed,
                reason_codes=("ACTIVE_SETUP_CONTINUATION_DEDUPLICATED", *candidate.reason_codes),
                evaluated_conditions=(
                    f"active_setup_signal_id={next_active.signal_id} ({next_active.action})",
                    *candidate.evaluated_conditions,
                ),
                blocking_codes=fw.blocking_codes,
                invalidation_conditions=(),
                summary_text=(
                    f"WAIT (continuation deduplicated): {next_active.action} "
                    f"{next_active.signal_id[:12]} remains active."
                ),
                dq_summary=fw.summary,
                invalidation_summary=(
                    f"Active setup {next_active.signal_id[:12]} governs invalidation and expiry."
                ),
                expires_after_bars=None,
                expires_after_bar_start_utc=None,
                close_price=close_f,
                active_setup_signal_id=next_active.signal_id,
            )
        elif next_active is not None:
            primary = self._build_record(
                record=record,
                dq_context=dq_context,
                action=candidate.action,
                lifecycle_state="confirmed",
                firewall_passed=fw.passed,
                reason_codes=candidate.reason_codes,
                evaluated_conditions=candidate.evaluated_conditions,
                blocking_codes=fw.blocking_codes,
                invalidation_conditions=candidate.invalidation_conditions,
                summary_text=candidate.summary_text,
                dq_summary=fw.summary,
                invalidation_summary=candidate.invalidation_summary,
                expires_after_bars=candidate.expires_after_bars,
                expires_after_bar_start_utc=candidate.expires_after_bar_start_utc,
                close_price=close_f,
                active_setup_signal_id=next_active.signal_id,
            )
        else:
            primary = self._build_record(
                record=record,
                dq_context=dq_context,
                action=candidate.action,
                lifecycle_state="confirmed",
                firewall_passed=fw.passed,
                reason_codes=candidate.reason_codes,
                evaluated_conditions=candidate.evaluated_conditions,
                blocking_codes=fw.blocking_codes,
                invalidation_conditions=candidate.invalidation_conditions,
                summary_text=candidate.summary_text,
                dq_summary=fw.summary,
                invalidation_summary=candidate.invalidation_summary,
                expires_after_bars=candidate.expires_after_bars,
                expires_after_bar_start_utc=candidate.expires_after_bar_start_utc,
                close_price=close_f,
            )
            if candidate.action in ("BUY SETUP", "SELL SETUP"):
                next_active = _ActiveSetup(
                    signal_id=primary.signal_id,
                    action=candidate.action,
                    opened_bar_index=next_bar_idx,
                    opened_bar_start_utc=record.bar_start_utc,
                    expires_after_bars=self._config.expiry_bars,
                    check_ema_alignment=self._config.require_ema_alignment,
                    vwap_anchor=(
                        record.session_vwap_proxy
                        if self._config.require_price_vs_vwap_proxy
                        else None
                    ),
                    rsi_min=self._config.rsi_long_min,
                    rsi_max=self._config.rsi_short_max,
                )

        # Orphan-prevention invariant: never replace an active setup without closing it first.
        if (
            prior_active is not None
            and next_active is not None
            and next_active.signal_id != prior_active.signal_id
            and not any(
                e.lifecycle_state in ("invalidated", "expired")
                and e.supersedes_signal_id == prior_active.signal_id
                for e in staged_events
            )
        ):
            raise SignalInputError(
                f"Invariant violation: active setup {prior_active.signal_id} cannot be replaced "
                "without an explicit closing lifecycle event."
            )

        staged_events.append(primary)
        next_events = self._events + tuple(staged_events)
        self._instrument_key = record.instrument_key
        self._last_bar_start_utc = record.bar_start_utc
        self._closed_bar_index = next_bar_idx
        self._active_setup = next_active
        self._events = next_events
        return primary


def evaluate_signal_batch(
    records: Sequence[FeatureRecord],
    dq_contexts: Sequence[DataQualityContext],
    *,
    config: SignalRuleConfig | None = None,
    close_prices: Sequence[float | None] | None = None,
) -> SignalBatchResult:
    """Deterministically evaluate a sequence of closed feature bars into immutable events."""
    if len(records) != len(dq_contexts):
        raise SignalInputError("records and dq_contexts must have equal length.")
    if close_prices is not None and len(close_prices) != len(records):
        raise SignalInputError("close_prices length must match records length.")

    engine = SignalEngine(config=config)
    for idx, (rec, dq) in enumerate(zip(records, dq_contexts, strict=True)):
        cp = close_prices[idx] if close_prices is not None else None
        engine.evaluate_bar(rec, dq, bar_is_closed=True, close_price=cp)

    events = engine.events
    action_counts: Counter[str] = Counter(e.action for e in events)
    lifecycle_counts: Counter[str] = Counter(e.lifecycle_state for e in events)
    block_counts: Counter[str] = Counter()
    fw_blocked = 0
    for e in events:
        if not e.firewall_passed:
            fw_blocked += 1
            block_counts.update(e.explanation.blocking_reason_codes)

    summary = SignalBatchSummary(
        instrument_key=records[0].instrument_key if records else None,
        event_count=len(events),
        action_counts=dict(action_counts),
        lifecycle_counts=dict(lifecycle_counts),
        firewall_blocked_count=fw_blocked,
        blocking_reason_counts=dict(block_counts),
        replay_digest=compute_replay_digest(events),
        config_hash=engine.config.config_hash,
        rule_id=engine.config.rule_id,
        rule_version=engine.config.rule_version,
        rule_approval_status=engine.config.approval_status,
    )
    return SignalBatchResult(events=events, summary=summary)
