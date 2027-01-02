"""Deterministic, strictly causal, atomic Phase 4 rule-based signal engine.

Key guarantees:
- Transparent configurable rules only (zero ML, zero broker/order execution).
- Mandatory fail-closed data-quality firewall runs BEFORE every rule evaluation.
- Outputs ``BUY SETUP``, ``SELL SETUP`` (informational only in cash long-only mode),
  ``WAIT``, or ``NO TRADE``.
- Distinguishes ``forming``, ``confirmed``, ``invalidated``, and ``expired`` states;
  closed-bar signal records are immutable and appended to a replay-verifiable ledger
  (lifecycle transitions emit new records linked via ``supersedes_signal_id``).
- ``confidence.value`` is always ``None`` with ``calibration_status='NOT_CALIBRATED'``
  until an independent calibration artifact is explicitly supplied.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta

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
    compute_replay_digest,
    parse_utc_iso_strict,
)


@dataclass(frozen=True)
class _ActiveSetup:
    signal_id: str
    action: SignalAction  # "BUY SETUP" | "SELL SETUP"
    opened_bar_index: int
    opened_bar_start_utc: str
    expires_after_bars: int
    vwap_anchor: float | None
    rsi_min: float | None
    rsi_max: float | None


def _compute_signal_id(
    *,
    instrument_key: str,
    interval: str,
    bar_start_utc: str,
    bar_end_utc: str,
    lifecycle_state: SignalLifecycleState,
    action: SignalAction,
    config_hash: str,
    series_input_digest: str,
    supersedes_signal_id: str | None,
) -> str:
    payload = json.dumps(
        {
            "action": action,
            "bar_end_utc": bar_end_utc,
            "bar_start_utc": bar_start_utc,
            "config_hash": config_hash,
            "instrument_key": instrument_key,
            "interval": interval,
            "lifecycle_state": lifecycle_state,
            "series_input_digest": series_input_digest,
            "signal_engine_version": SIGNAL_ENGINE_VERSION,
            "signal_schema_version": SIGNAL_SCHEMA_VERSION,
            "supersedes_signal_id": supersedes_signal_id,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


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
    """Atomic, strictly causal Phase 4 rule-based signal engine."""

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
        """Immutable append-only ledger of all emitted signal and lifecycle records."""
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
    ) -> SignalRecord:
        informational_only = action == "SELL SETUP"
        sig_id = _compute_signal_id(
            instrument_key=record.instrument_key,
            interval=record.interval,
            bar_start_utc=record.bar_start_utc,
            bar_end_utc=record.bar_end_utc,
            lifecycle_state=lifecycle_state,
            action=action,
            config_hash=self._config.config_hash,
            series_input_digest=record.series_input_digest,
            supersedes_signal_id=supersedes_signal_id,
        )
        return SignalRecord(
            signal_id=sig_id,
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
        )

    def _check_prior_setup_lifecycle(
        self,
        *,
        active: _ActiveSetup,
        bar_idx: int,
        record: FeatureRecord,
        close_price: float | None,
        firewall_passed: bool,
    ) -> tuple[SignalLifecycleState | None, tuple[str, ...], str]:
        if not firewall_passed:
            return (
                "invalidated",
                ("PRIOR_SETUP_INVALIDATED_DQ_FIREWALL",),
                "Prior setup invalidated because current bar failed data-quality firewall.",
            )
        if active.action == "BUY SETUP":
            if record.ema_alignment is not None and record.ema_alignment != "UP":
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
            if record.ema_alignment is not None and record.ema_alignment != "DOWN":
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
        """Evaluate one causal feature bar atomically; return the primary ``SignalRecord``.

        - When ``bar_is_closed=False``, emits a non-immutable ``forming`` record
          (strictly ``WAIT`` or ``NO TRADE``) without mutating closed-bar state.
        - When ``bar_is_closed=True``, computes any lifecycle transition for the prior
          active setup plus the new immutable closed-bar record, and commits atomically.
        """
        if not isinstance(record, FeatureRecord):
            raise TypeError(f"record must be FeatureRecord (got {type(record).__name__}).")
        if not isinstance(dq_context, DataQualityContext):
            raise TypeError(
                f"dq_context must be DataQualityContext (got {type(dq_context).__name__})."
            )
        if not isinstance(bar_is_closed, bool):
            raise TypeError("bar_is_closed must be an actual bool.")
        if close_price is not None and (
            isinstance(close_price, bool)
            or not isinstance(close_price, (int, float))
            or close_price <= 0.0
        ):
            raise SignalInputError(
                f"close_price must be a positive number or None (got {close_price!r})."
            )
        close_f = float(close_price) if close_price is not None else None

        if self._instrument_key is not None and record.instrument_key != self._instrument_key:
            raise SignalInputError(
                f"Single-instrument engine expected {self._instrument_key!r}, "
                f"got {record.instrument_key!r}."
            )
        bar_start_dt = parse_utc_iso_strict(record.bar_start_utc, "record.bar_start_utc")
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
            )

        # Stage all closed-bar transitions before committing atomically.
        next_bar_idx = self._closed_bar_index + 1
        staged_events: list[SignalRecord] = []
        next_active = self._active_setup

        if self._active_setup is not None:
            trans_state, trans_codes, trans_summary = self._check_prior_setup_lifecycle(
                active=self._active_setup,
                bar_idx=next_bar_idx,
                record=record,
                close_price=close_f,
                firewall_passed=fw.passed,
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
                        supersedes_signal_id=self._active_setup.signal_id,
                    )
                )
                next_active = None

        # Evaluate primary closed-bar action.
        inv_conds: tuple[InvalidationCondition, ...] = ()
        exp_bars: int | None = None
        exp_utc: str | None = None
        eval_conds: list[str] = []
        primary_codes: list[str] = []

        if not fw.passed:
            action: SignalAction = "NO TRADE"
            primary_codes.extend(fw.blocking_codes)
            summary_text = f"Suppressed by data-quality firewall: {', '.join(fw.blocking_codes)}."
            inv_summary = "N/A (suppressed by data-quality firewall)."
        elif not self._config.enabled or self._config.approval_status != "APPROVED_FOR_RESEARCH":
            action = "NO TRADE"
            primary_codes.append("RULE_CONFIG_UNAPPROVED_DISABLED")
            eval_conds.append(
                f"enabled={self._config.enabled}, approval_status={self._config.approval_status}"
            )
            summary_text = (
                "Rule configuration is disabled/unapproved (DRAFT_UNAPPROVED); no setup emitted."
            )
            inv_summary = "N/A (rule configuration disabled)."
        elif not self._config.has_complete_thresholds:
            action = "NO TRADE"
            primary_codes.append("RULE_THRESHOLDS_UNSPECIFIED")
            summary_text = "Rule thresholds are unspecified; refusing to invent trading thresholds."
            inv_summary = "N/A (missing explicit thresholds)."
        else:
            missing_ind = [
                name
                for name, val in (
                    ("ema_alignment", record.ema_alignment),
                    ("rsi", record.rsi),
                    ("atr_normalized_ema_spread", record.atr_normalized_ema_spread),
                    ("relative_volume_same_slot", record.relative_volume_same_slot),
                    ("session_vwap_proxy", record.session_vwap_proxy),
                )
                if val is None
            ]
            if self._config.require_price_vs_vwap_proxy and close_f is None:
                missing_ind.append("close_price")
            if missing_ind:
                action = "WAIT"
                primary_codes.append("INDICATOR_VALUE_UNAVAILABLE")
                eval_conds.append(f"missing_inputs={','.join(missing_ind)}")
                summary_text = f"WAIT: required inputs unavailable ({', '.join(missing_ind)})."
                inv_summary = "N/A (no setup emitted)."
            else:
                rsi_val = record.rsi
                spread_val = record.atr_normalized_ema_spread
                rvol_val = record.relative_volume_same_slot
                vwap_proxy = record.session_vwap_proxy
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
                    or vwap_proxy is None
                    or rsi_long_min is None
                    or rsi_long_max is None
                    or rsi_short_min is None
                    or rsi_short_max is None
                    or min_spread is None
                    or min_rvol is None
                ):
                    raise SignalInputError(
                        "Invariant violation: validated indicator or threshold is None."
                    )

                rvol_ok = rvol_val >= min_rvol
                eval_conds.append(f"rvol_same_slot={rvol_val:.4f} >= {min_rvol}: {rvol_ok}")
                long_align = (
                    not self._config.require_ema_alignment
                ) or record.ema_alignment == "UP"
                short_align = (
                    not self._config.require_ema_alignment
                ) or record.ema_alignment == "DOWN"
                long_rsi = rsi_long_min <= rsi_val <= rsi_long_max
                short_rsi = rsi_short_min <= rsi_val <= rsi_short_max
                long_spread = spread_val >= min_spread
                short_spread = spread_val <= -min_spread
                long_vwap = (
                    True
                    if (not self._config.require_price_vs_vwap_proxy or close_f is None)
                    else close_f >= vwap_proxy
                )
                short_vwap = (
                    True
                    if (not self._config.require_price_vs_vwap_proxy or close_f is None)
                    else close_f <= vwap_proxy
                )
                eval_conds.extend(
                    [
                        f"ema_alignment={record.ema_alignment} "
                        f"(long_ok={long_align}, short_ok={short_align})",
                        f"rsi={rsi_val:.4f} (long_ok={long_rsi}, short_ok={short_rsi})",
                        f"atr_norm_ema_spread={spread_val:.4f} "
                        f"(long_ok={long_spread}, short_ok={short_spread})",
                        f"price_vs_vwap_proxy (long_ok={long_vwap}, short_ok={short_vwap})",
                    ]
                )

                if rvol_ok and long_align and long_rsi and long_spread and long_vwap:
                    action = "BUY SETUP"
                    primary_codes.extend(
                        [
                            "RULE_EMA_ALIGNED_UP",
                            "RULE_RSI_IN_LONG_BAND",
                            "RULE_EMA_SPREAD_POSITIVE",
                            "RULE_SAME_SLOT_RVOL_CONFIRMED",
                        ]
                    )
                    if self._config.require_price_vs_vwap_proxy:
                        primary_codes.append("RULE_PRICE_AT_OR_ABOVE_VWAP_PROXY")
                    inv_conds = (
                        InvalidationCondition(
                            code="PRIOR_SETUP_INVALIDATED_EMA_ALIGNMENT",
                            metric="ema_alignment",
                            operator="!=",
                            threshold="UP",
                            description="Trend alignment no longer UP.",
                        ),
                        InvalidationCondition(
                            code="PRIOR_SETUP_INVALIDATED_BELOW_VWAP_PROXY",
                            metric="close_price",
                            operator="<",
                            threshold=f"{vwap_proxy:.4f}",
                            description="Completed bar close drops below setup session VWAP proxy.",
                        ),
                        InvalidationCondition(
                            code="PRIOR_SETUP_INVALIDATED_RSI_BREACH",
                            metric="rsi",
                            operator="<",
                            threshold=f"{rsi_long_min}",
                            description="RSI drops below configured long floor.",
                        ),
                    )
                    exp_bars = self._config.expiry_bars
                    exp_utc = (bar_start_dt + timedelta(minutes=5 * exp_bars)).isoformat()
                    summary_text = (
                        f"Confirmed BUY SETUP on {record.trading_symbol or record.instrument_key} "
                        f"at {record.exchange_local_date} {record.exchange_local_time} IST."
                    )
                    inv_summary = (
                        f"Invalidated on EMA!=UP, close<{vwap_proxy:.4f}, "
                        f"RSI<{rsi_long_min}, DQ failure, or expiry after {exp_bars} bars."
                    )
                elif (
                    self._config.allow_sell_setup_informational
                    and rvol_ok
                    and short_align
                    and short_rsi
                    and short_spread
                    and short_vwap
                ):
                    action = "SELL SETUP"
                    primary_codes.extend(
                        [
                            "RULE_EMA_ALIGNED_DOWN",
                            "RULE_RSI_IN_SHORT_BAND",
                            "RULE_EMA_SPREAD_NEGATIVE",
                            "RULE_SAME_SLOT_RVOL_CONFIRMED",
                            "SELL_SETUP_INFORMATIONAL_ONLY",
                        ]
                    )
                    if self._config.require_price_vs_vwap_proxy:
                        primary_codes.append("RULE_PRICE_AT_OR_BELOW_VWAP_PROXY")
                    inv_conds = (
                        InvalidationCondition(
                            code="PRIOR_SETUP_INVALIDATED_EMA_ALIGNMENT",
                            metric="ema_alignment",
                            operator="!=",
                            threshold="DOWN",
                            description="Trend alignment no longer DOWN.",
                        ),
                        InvalidationCondition(
                            code="PRIOR_SETUP_INVALIDATED_ABOVE_VWAP_PROXY",
                            metric="close_price",
                            operator=">",
                            threshold=f"{vwap_proxy:.4f}",
                            description="Completed bar close rises above setup session VWAP proxy.",
                        ),
                        InvalidationCondition(
                            code="PRIOR_SETUP_INVALIDATED_RSI_BREACH",
                            metric="rsi",
                            operator=">",
                            threshold=f"{rsi_short_max}",
                            description="RSI rises above configured short ceiling.",
                        ),
                    )
                    exp_bars = self._config.expiry_bars
                    exp_utc = (bar_start_dt + timedelta(minutes=5 * exp_bars)).isoformat()
                    summary_text = (
                        f"Confirmed informational-only SELL SETUP on "
                        f"{record.trading_symbol or record.instrument_key} "
                        f"at {record.exchange_local_date} {record.exchange_local_time} IST."
                    )
                    inv_summary = (
                        f"Invalidated on EMA!=DOWN, close>{vwap_proxy:.4f}, "
                        f"RSI>{rsi_short_max}, DQ failure, or expiry after {exp_bars} bars."
                    )
                else:
                    action = "WAIT"
                    primary_codes.append("RULE_CONDITIONS_NOT_MET")
                    summary_text = (
                        "WAIT: data-quality checks passed, rule conditions not satisfied."
                    )
                    inv_summary = "N/A (no setup emitted)."

        primary = self._build_record(
            record=record,
            dq_context=dq_context,
            action=action,
            lifecycle_state="confirmed",
            firewall_passed=fw.passed,
            reason_codes=tuple(primary_codes),
            evaluated_conditions=tuple(eval_conds),
            blocking_codes=fw.blocking_codes,
            invalidation_conditions=inv_conds,
            summary_text=summary_text,
            dq_summary=fw.summary,
            invalidation_summary=inv_summary,
            expires_after_bars=exp_bars,
            expires_after_bar_start_utc=exp_utc,
            close_price=close_f,
        )
        staged_events.append(primary)
        if action in ("BUY SETUP", "SELL SETUP"):
            next_active = _ActiveSetup(
                signal_id=primary.signal_id,
                action=action,
                opened_bar_index=next_bar_idx,
                opened_bar_start_utc=record.bar_start_utc,
                expires_after_bars=self._config.expiry_bars,
                vwap_anchor=record.session_vwap_proxy,
                rsi_min=self._config.rsi_long_min,
                rsi_max=self._config.rsi_short_max,
            )

        # Atomic reference-only commit.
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
