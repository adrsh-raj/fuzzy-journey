"""Unit, firewall, lifecycle, no-lookahead, atomicity, and replay tests for Phase 4 signals."""

from __future__ import annotations

import hashlib
import math
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from fuzzy_journey.features.config import (
    BURN_IN_POLICY_VERSION,
    CONFIG_HASH_VERSION,
    FEATURE_ENGINE_VERSION,
    FEATURE_SCHEMA_VERSION,
    SERIES_DIGEST_VERSION,
)
from fuzzy_journey.features.models import FeatureRecord
from fuzzy_journey.signals import (
    ConfidenceAssessment,
    DataQualityContext,
    SignalEngine,
    SignalInputError,
    SignalRecord,
    SignalRuleConfig,
    SignalStoreError,
    SQLiteSignalStore,
    compute_replay_digest,
    default_draft_rule_config,
    evaluate_data_quality_firewall,
    evaluate_signal_batch,
)

_DUMMY_SHA = "a" * 64


def _make_feature(
    *,
    bar_start: str = "2026-07-01T04:00:00+00:00",
    bar_end: str = "2026-07-01T04:05:00+00:00",
    local_date: str = "2026-07-01",
    local_time: str = "09:30:00",
    session_class: str = "continuous",
    series_bar_count: int = 260,
    burn_in_ready: bool = True,
    calendar_status: str = "VALIDATED",
    vwap_opening_gap: bool = False,
    vwap_missing_so_far: int = 0,
    vwap_completeness: str = "COMPLETE_SO_FAR",
    preceding_gap: bool = False,
    ema_alignment: str | None = "UP",
    rsi: float | None = 58.0,
    atr: float | None = 10.0,
    atr_intraday: float | None = 9.5,
    vwap_proxy: float | None = 100.0,
    ema_spread: float | None = 0.6,
    rvol_same_slot: float | None = 1.4,
    price_basis: str = "SPLIT_BONUS_ADJUSTED",
    corp_status: str = "split_bonus_adjusted",
    cas_status: str = "NOT_APPLICABLE",
    quality_flags: tuple[str, ...] = (),
) -> FeatureRecord:
    return FeatureRecord(
        exchange="NSE",
        segment="NSE_EQ",
        instrument_key="NSE_EQ|INE002A01018",
        trading_symbol="RELIANCE",
        interval="5m",
        bar_start_utc=bar_start,
        bar_end_utc=bar_end,
        available_at_utc=bar_end,
        exchange_local_date=local_date,
        exchange_local_time=local_time,
        session_class=session_class,
        session_classification_version="2.0",
        session_schedule_id="nse_eq_pre_cas_v2",
        historical_cas_eligibility_status=cas_status,
        provider="upstox",
        source_raw_sha256=_DUMMY_SHA,
        source_record_index=0,
        normalization_version="2.0",
        canonical_schema_version="2.0",
        corporate_action_adjustment_status=corp_status,
        feature_schema_version=FEATURE_SCHEMA_VERSION,
        feature_engine_version=FEATURE_ENGINE_VERSION,
        config_hash_version=CONFIG_HASH_VERSION,
        config_hash="b" * 64,
        series_id="NSE_EQ|INE002A01018:5m:2.0:split_bonus_adjusted",
        series_start_utc="2026-06-01T03:45:00+00:00",
        series_bar_count=series_bar_count,
        series_input_digest=hashlib.sha256(bar_start.encode()).hexdigest(),
        series_digest_version=SERIES_DIGEST_VERSION,
        vwap_session_start_utc=f"{local_date}T03:45:00+00:00",
        vwap_session_bar_count=4,
        burn_in_policy_version=BURN_IN_POLICY_VERSION,
        burn_in_min_bars=250,
        burn_in_ready=burn_in_ready,
        burn_in_status="READY" if burn_in_ready else "BURNING_IN",
        calendar_validation_status=calendar_status,  # type: ignore[arg-type]
        vwap_session_opening_gap=vwap_opening_gap,
        vwap_session_missing_slots_so_far=vwap_missing_so_far,
        vwap_session_completeness_so_far=vwap_completeness,  # type: ignore[arg-type]
        rsi=rsi,
        atr=atr,
        session_vwap_proxy=vwap_proxy,
        volume_sma=1000.0,
        relative_volume=1.2,
        realized_volatility=0.004,
        ema_alignment=ema_alignment,  # type: ignore[arg-type]
        atr_normalized_ema_spread=ema_spread,
        volatility_regime="NORMAL",
        volatility_regime_intraday="NORMAL",
        overnight_gap_return=None,
        intraday_bar_log_return=0.001,
        atr_intraday=atr_intraday,
        realized_volatility_intraday=0.0035,
        volume_same_slot_median=800.0,
        relative_volume_same_slot=rvol_same_slot,
        preceding_intraday_gap=preceding_gap,
        input_quality_flags=quality_flags,
        ema_by_period={9: 105.0, 20: 99.0, 50: 95.0},
        price_basis=price_basis,
        same_slot_identity="continuous:regular:09:30",
        same_slot_sample_count=15,
        same_slot_diagnostic="OK",
    )


def _passing_dq(as_of: str = "2026-07-01T04:05:30+00:00") -> DataQualityContext:
    return DataQualityContext(
        evaluation_as_of_utc=as_of,
        data_truth_gate_status="PASS",
        calendar_status="VERIFIED",
        expected_session_complete_so_far=True,
        quarantined_or_corrupt_detected=False,
        session_schedule_ambiguous=False,
        membership_verified_in_index=True,
        provenance_verified=True,
        cas_policy_confirmed=True,
        has_unhandled_corporate_action=False,
        input_dataset_fingerprint="c" * 64,
    )


def _research_config() -> SignalRuleConfig:
    """Explicit test-only synthetic research config (never shipped as default/approved)."""
    return SignalRuleConfig(
        rule_id="test_synthetic_rule",
        rule_version="0.0.1-test",
        approval_status="APPROVED_FOR_RESEARCH",
        enabled=True,
        expiry_bars=2,
        rsi_long_min=50.0,
        rsi_long_max=70.0,
        rsi_short_min=30.0,
        rsi_short_max=50.0,
        min_abs_atr_norm_ema_spread=0.25,
        min_relative_volume_same_slot=1.1,
    )


def test_draft_config_is_disabled_and_confidence_guard_enforced() -> None:
    cfg = default_draft_rule_config()
    assert cfg.approval_status == "DRAFT_UNAPPROVED"
    assert cfg.enabled is False
    assert cfg.has_complete_thresholds is False

    # Passing APPROVED_FOR_RESEARCH without thresholds must fail closed.
    with pytest.raises(ValueError, match="explicit rule thresholds"):
        SignalRuleConfig(approval_status="APPROVED_FOR_RESEARCH", enabled=True)

    # Uncalibrated confidence values are strictly forbidden.
    with pytest.raises(ValueError, match="Un-calibrated confidence"):
        ConfidenceAssessment(value=0.75, calibration_status="NOT_CALIBRATED")
    with pytest.raises(ValueError, match="calibration_ref"):
        ConfidenceAssessment(value=0.75, calibration_status="INDEPENDENTLY_CALIBRATED")
    ok_conf = ConfidenceAssessment(
        value=0.62,
        calibration_status="INDEPENDENTLY_CALIBRATED",
        calibration_ref="oos_calibration_report_2027_v1",
    )
    assert ok_conf.value == 0.62

    # Evaluating a clean bar under the default draft config emits NO TRADE.
    eng = SignalEngine()
    rec = eng.evaluate_bar(_make_feature(), _passing_dq(), close_price=102.0)
    assert rec.action == "NO TRADE"
    assert rec.lifecycle_state == "confirmed"
    assert "RULE_CONFIG_UNAPPROVED_DISABLED" in rec.reason_codes
    assert rec.confidence.value is None
    assert rec.confidence.calibration_status == "NOT_CALIBRATED"


def test_firewall_blocks_every_data_quality_failure_mode() -> None:
    cfg = _research_config()
    base_feat = _make_feature()
    base_dq = _passing_dq()

    cases = [
        (
            "blocked_gate",
            base_feat,
            replace(base_dq, data_truth_gate_status="BLOCKED"),
            "DQ_DATA_TRUTH_GATE_BLOCKED",
        ),
        (
            "partial_gate",
            base_feat,
            replace(base_dq, data_truth_gate_status="PARTIAL"),
            "DQ_DATA_TRUTH_GATE_PARTIAL",
        ),
        (
            "forming_watermark",
            base_feat,
            replace(base_dq, evaluation_as_of_utc="2026-07-01T04:04:59+00:00"),
            "DQ_BAR_NOT_COMPLETED_FORMING",
        ),
        (
            "stale_data",
            base_feat,
            replace(base_dq, evaluation_as_of_utc="2026-07-01T04:20:00+00:00"),
            "DQ_MARKET_DATA_STALE",
        ),
        (
            "unknown_cal",
            base_feat,
            replace(base_dq, calendar_status="UNKNOWN"),
            "DQ_CALENDAR_UNKNOWN",
        ),
        (
            "partial_cal",
            base_feat,
            replace(base_dq, calendar_status="PARTIAL"),
            "DQ_CALENDAR_PARTIAL_NOT_VERIFIED",
        ),
        (
            "unvalidated_cal",
            _make_feature(calendar_status="NOT_ASSESSED"),
            base_dq,
            "DQ_CALENDAR_NOT_VALIDATED",
        ),
        (
            "ambiguous_sched",
            base_feat,
            replace(base_dq, session_schedule_ambiguous=True),
            "DQ_SESSION_SCHEDULE_AMBIGUOUS",
        ),
        (
            "non_continuous",
            _make_feature(session_class="closing_auction"),
            base_dq,
            "DQ_NON_CONTINUOUS_SESSION",
        ),
        (
            "post_cas_unconfirmed",
            _make_feature(
                local_date="2026-12-08",
                bar_start="2026-12-08T04:00:00+00:00",
                bar_end="2026-12-08T04:05:00+00:00",
                cas_status="NOT_ASSESSED",
            ),
            replace(
                base_dq,
                evaluation_as_of_utc="2026-12-08T04:05:30+00:00",
                cas_policy_confirmed=False,
            ),
            "DQ_CAS_ELIGIBILITY_UNCONFIRMED",
        ),
        (
            "missing_exp_status",
            base_feat,
            replace(base_dq, expected_session_complete_so_far=None),
            "DQ_EXPECTED_COMPLETENESS_NOT_ASSESSED",
        ),
        (
            "incomplete_session",
            base_feat,
            replace(base_dq, expected_session_complete_so_far=False),
            "DQ_SESSION_INCOMPLETE_SO_FAR",
        ),
        (
            "vwap_partial",
            _make_feature(vwap_completeness="PARTIAL_SO_FAR", vwap_missing_so_far=1),
            base_dq,
            "DQ_VWAP_SESSION_PARTIAL_SO_FAR",
        ),
        ("intraday_gap", _make_feature(preceding_gap=True), base_dq, "DQ_INTRADAY_GAP_PRECEDING"),
        ("opening_gap", _make_feature(vwap_opening_gap=True), base_dq, "DQ_VWAP_OPENING_GAP"),
        (
            "burn_in_incomplete",
            _make_feature(series_bar_count=100, burn_in_ready=False),
            base_dq,
            "DQ_BURN_IN_INCOMPLETE",
        ),
        (
            "quarantined_ctx",
            base_feat,
            replace(base_dq, quarantined_or_corrupt_detected=True),
            "DQ_QUARANTINED_OR_CORRUPT_INPUT",
        ),
        (
            "corrupt_flag",
            _make_feature(quality_flags=("LOW_ABOVE_OPEN_CLOSE",)),
            base_dq,
            "DQ_INPUT_QUALITY_FLAG_CORRUPT",
        ),
        (
            "price_unconfirmed",
            _make_feature(price_basis="UNCONFIRMED", corp_status="unconfirmed"),
            base_dq,
            "DQ_PRICE_BASIS_UNCONFIRMED",
        ),
        (
            "price_disallowed",
            _make_feature(price_basis="RAW_UNADJUSTED", corp_status="raw_unadjusted"),
            base_dq,
            "DQ_PRICE_BASIS_DISALLOWED",
        ),
        (
            "unhandled_ca",
            base_feat,
            replace(base_dq, has_unhandled_corporate_action=True),
            "DQ_UNHANDLED_CORPORATE_ACTION",
        ),
        (
            "no_membership",
            base_feat,
            replace(base_dq, membership_verified_in_index=False),
            "DQ_MEMBERSHIP_NOT_VERIFIED",
        ),
        (
            "no_provenance",
            base_feat,
            replace(base_dq, provenance_verified=False),
            "DQ_PROVENANCE_UNRESOLVED",
        ),
        (
            "extra_code",
            base_feat,
            replace(base_dq, extra_blocking_codes=("UPSTREAM_HDFC_GAP",)),
            "UPSTREAM_HDFC_GAP",
        ),
    ]
    for label, feat, dq, expected_code in cases:
        fw = evaluate_data_quality_firewall(feat, dq, cfg)
        assert fw.passed is False, f"{label} unexpectedly passed firewall"
        assert expected_code in fw.blocking_codes, f"{label} missing {expected_code}"
        eng = SignalEngine(config=cfg)
        sig = eng.evaluate_bar(feat, dq, close_price=105.0)
        assert sig.action == "NO TRADE", f"{label} emitted {sig.action}"
        assert expected_code in sig.reason_codes


def test_buy_sell_wait_forming_invalidation_expiry_and_immutability() -> None:
    cfg = _research_config()
    eng = SignalEngine(config=cfg)

    # 1. Forming bar suppresses BUY SETUP and never mutates closed-bar state.
    f0 = _make_feature(bar_start="2026-07-01T04:00:00+00:00", bar_end="2026-07-01T04:05:00+00:00")
    forming = eng.evaluate_bar(f0, _passing_dq(), bar_is_closed=False, close_price=105.0)
    assert forming.lifecycle_state == "forming"
    assert forming.action == "WAIT"
    assert forming.is_closed_bar_immutable is False
    initial_events = eng.events
    initial_active = eng.active_setup_signal_id
    assert initial_events == ()
    assert initial_active is None

    # 2. Same bar closed -> confirmed BUY SETUP with full explanation & invalidation conditions.
    buy = eng.evaluate_bar(f0, _passing_dq(), bar_is_closed=True, close_price=105.0)
    assert buy.action == "BUY SETUP"
    assert buy.lifecycle_state == "confirmed"
    assert buy.informational_only is False
    assert buy.is_closed_bar_immutable is True
    assert buy.signal_timestamp_utc == buy.bar_end_utc
    assert buy.data_watermark_utc == "2026-07-01T04:05:30+00:00"
    assert len(buy.invalidation_conditions) == 3
    assert buy.expires_after_bars == 2
    assert eng.active_setup_signal_id == buy.signal_id

    # Deep immutability checks.
    with pytest.raises(TypeError):
        buy.input_features["rsi"] = 0.0  # type: ignore[index]

    # 3. Duplicate / out-of-order bar raises SignalInputError atomically without mutating state.
    events_before = eng.events
    with pytest.raises(SignalInputError, match="Non-monotonic"):
        eng.evaluate_bar(f0, _passing_dq(), bar_is_closed=True, close_price=105.0)
    assert eng.events == events_before

    # 4. Next bar drops below VWAP proxy -> invalidated via NEW linked event (original immutable).
    f1 = _make_feature(
        bar_start="2026-07-01T04:05:00+00:00",
        bar_end="2026-07-01T04:10:00+00:00",
        local_time="09:35:00",
    )
    dq1 = _passing_dq("2026-07-01T04:10:30+00:00")
    eng.evaluate_bar(f1, dq1, bar_is_closed=True, close_price=98.0)
    assert len(eng.events) == 3  # buy + invalidated transition + primary WAIT
    inv_evt = eng.events[1]
    assert inv_evt.lifecycle_state == "invalidated"
    assert inv_evt.supersedes_signal_id == buy.signal_id
    assert "PRIOR_SETUP_INVALIDATED_BELOW_VWAP_PROXY" in inv_evt.reason_codes
    assert eng.events[0] == buy  # Original closed-bar record untouched!

    # 5. Informational-only SELL SETUP followed by expiry after 2 bars.
    f2 = _make_feature(
        bar_start="2026-07-01T04:10:00+00:00",
        bar_end="2026-07-01T04:15:00+00:00",
        local_time="09:40:00",
        ema_alignment="DOWN",
        rsi=40.0,
        ema_spread=-0.5,
    )
    sell = eng.evaluate_bar(f2, _passing_dq("2026-07-01T04:15:30+00:00"), close_price=95.0)
    assert sell.action == "SELL SETUP"
    assert sell.informational_only is True
    assert "SELL_SETUP_INFORMATIONAL_ONLY" in sell.reason_codes

    f3 = _make_feature(
        bar_start="2026-07-01T04:15:00+00:00",
        bar_end="2026-07-01T04:20:00+00:00",
        local_time="09:45:00",
        ema_alignment="DOWN",
        rsi=40.0,
        ema_spread=-0.5,
        rvol_same_slot=0.9,
    )
    f4 = _make_feature(
        bar_start="2026-07-01T04:20:00+00:00",
        bar_end="2026-07-01T04:25:00+00:00",
        local_time="09:50:00",
        ema_alignment="DOWN",
        rsi=40.0,
        ema_spread=-0.5,
        rvol_same_slot=0.9,
    )
    eng.evaluate_bar(f3, _passing_dq("2026-07-01T04:20:30+00:00"), close_price=95.0)
    eng.evaluate_bar(f4, _passing_dq("2026-07-01T04:25:30+00:00"), close_price=95.0)
    exp_evts = [e for e in eng.events if e.lifecycle_state == "expired"]
    assert len(exp_evts) == 1
    assert exp_evts[0].supersedes_signal_id == sell.signal_id
    assert "PRIOR_SETUP_EXPIRED" in exp_evts[0].reason_codes


def test_deterministic_replay_and_no_lookahead_prefix_invariance() -> None:
    cfg = _research_config()
    feats = [
        _make_feature(
            bar_start=f"2026-07-01T04:{i * 5:02d}:00+00:00",
            bar_end=f"2026-07-01T04:{i * 5 + 5:02d}:00+00:00",
            local_time=f"09:{30 + i * 5:02d}:00",
            rvol_same_slot=1.5 if i == 0 else 0.8,
        )
        for i in range(4)
    ]
    dqs = [_passing_dq(f"2026-07-01T04:{i * 5 + 5:02d}:30+00:00") for i in range(4)]
    closes = [105.0, 105.0, 105.0, 105.0]

    r1 = evaluate_signal_batch(feats, dqs, config=cfg, close_prices=closes)
    r2 = evaluate_signal_batch(feats, dqs, config=cfg, close_prices=closes)
    assert r1.summary.replay_digest == r2.summary.replay_digest
    assert r1.summary.replay_digest == compute_replay_digest(r1.events)

    # Prefix invariance: adding future bars never alters earlier emitted closed-bar events.
    prefix = evaluate_signal_batch(feats[:2], dqs[:2], config=cfg, close_prices=closes[:2])
    assert r1.events[: len(prefix.events)] == prefix.events


def _assert_no_orphaned_setups(
    events: tuple[SignalRecord, ...],
    active_id: str | None,
) -> None:
    opened = [
        e.signal_id
        for e in events
        if e.lifecycle_state == "confirmed" and e.action in ("BUY SETUP", "SELL SETUP")
    ]
    closed_by: dict[str, list[SignalRecord]] = {}
    for e in events:
        if e.lifecycle_state in ("invalidated", "expired"):
            assert e.supersedes_signal_id is not None
            closed_by.setdefault(e.supersedes_signal_id, []).append(e)
    for sid in opened:
        closers = closed_by.get(sid, [])
        if sid == active_id:
            assert closers == [], f"Active setup {sid} should not already be closed."
        else:
            assert len(closers) == 1, f"Setup {sid} expected 1 closing event, got {len(closers)}."


def test_active_lifecycle_repeated_buy_sell_opposite_and_dq_invalidation() -> None:
    cfg = _research_config()
    eng = SignalEngine(config=cfg)

    def _buy_bar(idx: int) -> tuple[FeatureRecord, DataQualityContext]:
        m_start = idx * 5
        m_end = m_start + 5
        return (
            _make_feature(
                bar_start=f"2026-07-01T04:{m_start:02d}:00+00:00",
                bar_end=f"2026-07-01T04:{m_end:02d}:00+00:00",
                local_time=f"09:{30 + m_start:02d}:00",
            ),
            _passing_dq(f"2026-07-01T04:{m_end:02d}:30+00:00"),
        )

    # Bar 0: opens BUY SETUP (expiry_bars=2).
    f0, dq0 = _buy_bar(0)
    buy0 = eng.evaluate_bar(f0, dq0, close_price=105.0)
    assert buy0.action == "BUY SETUP"
    active_after_buy0 = eng.active_setup_signal_id
    assert active_after_buy0 == buy0.signal_id

    # Bar 1: repeated BUY condition -> deduplicated WAIT; active setup NOT replaced.
    f1, dq1 = _buy_bar(1)
    cont = eng.evaluate_bar(f1, dq1, close_price=106.0)
    assert cont.action == "WAIT"
    assert cont.active_setup_signal_id == buy0.signal_id
    assert cont.supersedes_signal_id is None
    assert "ACTIVE_SETUP_CONTINUATION_DEDUPLICATED" in cont.reason_codes
    active_after_cont = eng.active_setup_signal_id
    assert active_after_cont == buy0.signal_id

    # Bar 2: buy0 expires (2 completed bars elapsed), THEN fresh BUY opens cleanly.
    f2, dq2 = _buy_bar(2)
    buy2 = eng.evaluate_bar(f2, dq2, close_price=107.0)
    exp_evts = [e for e in eng.events if e.supersedes_signal_id == buy0.signal_id]
    assert len(exp_evts) == 1
    assert exp_evts[0].lifecycle_state == "expired"
    assert buy2.action == "BUY SETUP"
    assert buy2.signal_id != buy0.signal_id
    active_after_buy2 = eng.active_setup_signal_id
    assert active_after_buy2 == buy2.signal_id

    # Bar 3: DQ failure closes buy2 via PRIOR_SETUP_INVALIDATED_DQ_FIREWALL + primary NO TRADE.
    f3, dq3 = _buy_bar(3)
    nt = eng.evaluate_bar(
        f3,
        replace(dq3, data_truth_gate_status="BLOCKED"),
        close_price=107.0,
    )
    assert nt.action == "NO TRADE"
    assert "DQ_DATA_TRUTH_GATE_BLOCKED" in nt.reason_codes
    active_after_dq = eng.active_setup_signal_id
    assert active_after_dq is None
    inv_dq = [e for e in eng.events if e.supersedes_signal_id == buy2.signal_id]
    assert len(inv_dq) == 1
    assert inv_dq[0].lifecycle_state == "invalidated"
    assert "PRIOR_SETUP_INVALIDATED_DQ_FIREWALL" in inv_dq[0].reason_codes
    _assert_no_orphaned_setups(eng.events, active_after_dq)

    # Repeated SELL SETUP deduplication + expiry.
    eng_sell = SignalEngine(config=cfg)
    s0 = _make_feature(
        bar_start="2026-07-01T04:00:00+00:00",
        bar_end="2026-07-01T04:05:00+00:00",
        local_time="09:30:00",
        ema_alignment="DOWN",
        rsi=40.0,
        ema_spread=-0.5,
    )
    s1 = _make_feature(
        bar_start="2026-07-01T04:05:00+00:00",
        bar_end="2026-07-01T04:10:00+00:00",
        local_time="09:35:00",
        ema_alignment="DOWN",
        rsi=40.0,
        ema_spread=-0.5,
    )
    s2 = _make_feature(
        bar_start="2026-07-01T04:10:00+00:00",
        bar_end="2026-07-01T04:15:00+00:00",
        local_time="09:40:00",
        ema_alignment="DOWN",
        rsi=40.0,
        ema_spread=-0.5,
    )
    sell0 = eng_sell.evaluate_bar(s0, _passing_dq("2026-07-01T04:05:30+00:00"), close_price=95.0)
    sell_cont = eng_sell.evaluate_bar(
        s1, _passing_dq("2026-07-01T04:10:30+00:00"), close_price=94.0
    )
    sell2 = eng_sell.evaluate_bar(s2, _passing_dq("2026-07-01T04:15:30+00:00"), close_price=93.0)
    assert sell0.action == "SELL SETUP" and sell0.informational_only is True
    assert sell_cont.action == "WAIT"
    assert sell_cont.active_setup_signal_id == sell0.signal_id
    assert "ACTIVE_SETUP_CONTINUATION_DEDUPLICATED" in sell_cont.reason_codes
    assert sell2.action == "SELL SETUP" and sell2.signal_id != sell0.signal_id
    _assert_no_orphaned_setups(eng_sell.events, eng_sell.active_setup_signal_id)

    # Opposite setup with optional indicators disabled closes prior setup cleanly.
    opt_cfg = SignalRuleConfig(
        rule_id="test_optional_opposite",
        rule_version="0.0.1-test",
        approval_status="APPROVED_FOR_RESEARCH",
        enabled=True,
        expiry_bars=5,
        require_ema_alignment=False,
        require_price_vs_vwap_proxy=False,
        rsi_long_min=50.0,
        rsi_long_max=70.0,
        rsi_short_min=30.0,
        rsi_short_max=50.0,
        min_abs_atr_norm_ema_spread=0.25,
        min_relative_volume_same_slot=1.1,
    )
    eng_opp = SignalEngine(config=opt_cfg)
    ob0 = _make_feature(
        bar_start="2026-07-01T04:00:00+00:00",
        bar_end="2026-07-01T04:05:00+00:00",
        local_time="09:30:00",
        ema_alignment=None,
        vwap_proxy=None,
        rsi=55.0,
        ema_spread=0.5,
    )
    # Boundary RSI=50.0 does NOT breach rsi_long_min=50.0, yet spread=-0.5 triggers SELL SETUP.
    ob1 = _make_feature(
        bar_start="2026-07-01T04:05:00+00:00",
        bar_end="2026-07-01T04:10:00+00:00",
        local_time="09:35:00",
        ema_alignment=None,
        vwap_proxy=None,
        rsi=50.0,
        ema_spread=-0.5,
    )
    b_open = eng_opp.evaluate_bar(ob0, _passing_dq("2026-07-01T04:05:30+00:00"), close_price=None)
    s_opp = eng_opp.evaluate_bar(ob1, _passing_dq("2026-07-01T04:10:30+00:00"), close_price=None)
    assert b_open.action == "BUY SETUP"
    assert len(b_open.invalidation_conditions) == 1  # RSI only; EMA & VWAP disabled!
    assert s_opp.action == "SELL SETUP" and s_opp.informational_only is True
    opp_closers = [e for e in eng_opp.events if e.supersedes_signal_id == b_open.signal_id]
    assert len(opp_closers) == 1
    assert "PRIOR_SETUP_INVALIDATED_OPPOSITE_SETUP" in opp_closers[0].reason_codes
    _assert_no_orphaned_setups(eng_opp.events, eng_opp.active_setup_signal_id)


def test_strict_five_minute_contract_and_atomicity_on_invalid_inputs() -> None:
    cfg = _research_config()
    eng = SignalEngine(config=cfg)
    base = _make_feature()
    seed = eng.evaluate_bar(base, _passing_dq(), close_price=105.0)
    assert seed.action == "BUY SETUP"
    snap_events = eng.events
    snap_active = eng.active_setup_signal_id

    # Helper to construct FeatureRecord mutated past __post_init__ for defense-in-depth checks.
    def _mutated(**overrides: object) -> FeatureRecord:
        f = _make_feature(
            bar_start="2026-07-01T04:05:00+00:00",
            bar_end="2026-07-01T04:10:00+00:00",
            local_time="09:35:00",
        )
        for k, v in overrides.items():
            object.__setattr__(f, k, v)
        return f

    invalid_close_values: list[object] = [
        math.nan,
        math.inf,
        -math.inf,
        0.0,
        -1.0,
        True,
        False,
        "100.0",
    ]
    valid_next = _make_feature(
        bar_start="2026-07-01T04:05:00+00:00",
        bar_end="2026-07-01T04:10:00+00:00",
        local_time="09:35:00",
    )
    dq_next = _passing_dq("2026-07-01T04:10:30+00:00")
    for bad_close in invalid_close_values:
        with pytest.raises(SignalInputError, match="close_price"):
            eng.evaluate_bar(valid_next, dq_next, close_price=bad_close)  # type: ignore[arg-type]
        assert eng.events == snap_events
        assert eng.active_setup_signal_id == snap_active

    contract_cases = [
        ("bad_interval_1m", _mutated(interval="1m"), "interval='5m'"),
        ("bad_interval_15m", _mutated(interval="15m"), "interval='5m'"),
        (
            "bad_duration_4m",
            _mutated(
                bar_end_utc="2026-07-01T04:09:00+00:00",
                available_at_utc="2026-07-01T04:09:00+00:00",
            ),
            "300s",
        ),
        (
            "bad_duration_6m",
            _mutated(
                bar_end_utc="2026-07-01T04:11:00+00:00",
                available_at_utc="2026-07-01T04:11:00+00:00",
            ),
            "300s",
        ),
        (
            "off_grid",
            _mutated(
                bar_start_utc="2026-07-01T04:06:00+00:00",
                bar_end_utc="2026-07-01T04:11:00+00:00",
                available_at_utc="2026-07-01T04:11:00+00:00",
                exchange_local_time="09:36:00",
            ),
            "5-minute boundary",
        ),
        (
            "bad_available_at",
            _mutated(available_at_utc="2026-07-01T04:10:01+00:00"),
            "available_at_utc",
        ),
        ("bad_ist_date", _mutated(exchange_local_date="2026-07-02"), "exchange_local_date"),
        ("bad_ist_time", _mutated(exchange_local_time="09:40:00"), "exchange_local_time"),
        ("wrong_inst", _mutated(instrument_key="NSE_EQ|INE040A01034"), "Single-instrument"),
        ("dup_bar", _make_feature(), "Non-monotonic"),
        (
            "earlier_bar",
            _make_feature(
                bar_start="2026-07-01T03:55:00+00:00",
                bar_end="2026-07-01T04:00:00+00:00",
                local_time="09:25:00",
            ),
            "Non-monotonic",
        ),
    ]
    for label, bad_feat, pattern in contract_cases:
        with pytest.raises(SignalInputError, match=pattern):
            eng.evaluate_bar(bad_feat, dq_next, close_price=105.0)
        assert eng.events == snap_events, f"State mutated on {label}"
        assert eng.active_setup_signal_id == snap_active, f"Active mutated on {label}"

    # Type errors also leave state untouched.
    with pytest.raises(TypeError):
        eng.evaluate_bar("not_a_record", dq_next)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        eng.evaluate_bar(valid_next, "not_a_dq")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        eng.evaluate_bar(valid_next, dq_next, bar_is_closed="yes")  # type: ignore[arg-type]
    assert eng.events == snap_events
    assert eng.active_setup_signal_id == snap_active


def test_signal_id_covers_full_semantic_provenance_and_rejects_tampering() -> None:
    cfg = _research_config()
    feat = _make_feature()

    def _eval(dq: DataQualityContext, close_price: float | None) -> SignalRecord:
        return SignalEngine(config=cfg).evaluate_bar(feat, dq, close_price=close_price)

    base = _eval(_passing_dq("2026-07-01T04:05:30+00:00"), 105.0)
    base_dup = _eval(_passing_dq("2026-07-01T04:05:30+00:00"), 105.0)
    assert base.signal_id == base_dup.signal_id

    diff_watermark = _eval(_passing_dq("2026-07-01T04:06:00+00:00"), 105.0)
    diff_fp = _eval(replace(_passing_dq(), input_dataset_fingerprint="d" * 64), 105.0)
    diff_close = _eval(_passing_dq(), 106.0)
    fw_stale = _eval(_passing_dq("2026-07-01T04:20:00+00:00"), 105.0)
    fw_cal = _eval(replace(_passing_dq(), calendar_status="UNKNOWN"), 105.0)

    ids = {
        base.signal_id,
        diff_watermark.signal_id,
        diff_fp.signal_id,
        diff_close.signal_id,
        fw_stale.signal_id,
        fw_cal.signal_id,
    }
    assert len(ids) == 6

    # Direct tampering with signal_id must fail SignalRecord.__post_init__.
    with pytest.raises(ValueError, match="signal_id mismatch"):
        replace(base, signal_id="0" * 64)
    # Invalidated event without supersedes_signal_id must fail.
    with pytest.raises(ValueError, match="supersedes_signal_id"):
        replace(base, lifecycle_state="invalidated", supersedes_signal_id=None)


def test_sqlite_signal_store_append_only_idempotency_and_integrity(tmp_path: Path) -> None:
    cfg = _research_config()
    feats = [
        _make_feature(
            bar_start=f"2026-07-01T04:{i * 5:02d}:00+00:00",
            bar_end=f"2026-07-01T04:{i * 5 + 5:02d}:00+00:00",
            local_time=f"09:{30 + i * 5:02d}:00",
        )
        for i in range(4)
    ]
    dqs = [_passing_dq(f"2026-07-01T04:{i * 5 + 5:02d}:30+00:00") for i in range(4)]
    batch = evaluate_signal_batch(feats, dqs, config=cfg, close_prices=[105.0, 106.0, 107.0, 98.0])

    db_path = tmp_path / "phase4_signals.sqlite3"
    with SQLiteSignalStore(db_path) as store:
        dry = store.append_batch(batch, recorded_at_utc="2026-07-01T04:25:00+00:00", dry_run=True)
        assert dry.dry_run is True
        assert dry.inserted_events == len(batch.events)
        assert not db_path.exists()

        first = store.append_batch(batch, recorded_at_utc="2026-07-01T04:25:00+00:00")
        assert first.inserted_events == len(batch.events)
        assert first.duplicate_events == 0
        assert db_path.is_file()

        second = store.append_batch(batch, recorded_at_utc="2026-07-01T04:26:00+00:00")
        assert second.inserted_events == 0
        assert second.duplicate_events == len(batch.events)
        assert second.run_id == first.run_id

        assert store.verify_integrity() == (len(batch.events), 0)
        loaded = store.list_event_payloads(instrument_key="NSE_EQ|INE002A01018")
        assert len(loaded) == len(batch.events)
        assert loaded[0] == batch.events[0].to_dict()

        # Run-id collision with differing digest fails closed.
        smaller = evaluate_signal_batch(feats[:1], dqs[:1], config=cfg, close_prices=[105.0])
        with pytest.raises(SignalStoreError, match="Run ID collision"):
            store.append_batch(
                smaller,
                recorded_at_utc="2026-07-01T04:27:00+00:00",
                run_id=first.run_id,
            )

        # Replay digest mismatch rolls back atomically.
        bad_batch = replace(batch, summary=replace(batch.summary, replay_digest="f" * 64))
        with pytest.raises(SignalStoreError, match="replay_digest mismatch"):
            store.append_batch(bad_batch, recorded_at_utc="2026-07-01T04:27:00+00:00")

    # SQLite triggers block UPDATE and DELETE directly at the DB layer.
    raw = sqlite3.connect(str(db_path))
    try:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            raw.execute("UPDATE signal_events SET action = 'WAIT'")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            raw.execute("DELETE FROM signal_events")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            raw.execute("UPDATE signal_runs SET notes = 'tampered'")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            raw.execute("DELETE FROM signal_runs")
        # Direct SQLite CHECK rejects non-5m interval rows.
        ev0 = batch.events[0]
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute(
                "INSERT INTO signal_events ("
                "signal_id, run_id, exchange, segment, instrument_key, trading_symbol, interval, "
                "bar_start_utc, bar_end_utc, signal_timestamp_utc, data_watermark_utc, "
                "exchange_local_date, exchange_local_time, action, lifecycle_state, "
                "informational_only, long_only_cash_mode, is_closed_bar_immutable, rule_id, "
                "rule_version, rule_approval_status, signal_schema_version, signal_engine_version, "
                "firewall_policy_version, config_hash, firewall_passed, reason_codes_json, "
                "input_features_json, invalidation_conditions_json, expires_after_bars, "
                "expires_after_bar_start_utc, confidence_json, explanation_json, "
                "input_dataset_fingerprint, supersedes_signal_id, active_setup_signal_id, "
                "canonical_payload_json"
                ") VALUES ("
                "?, ?, 'NSE', 'NSE_EQ', ?, 'RELIANCE', '1m', "
                "?, ?, ?, ?, '2026-07-01', '09:30:00', 'WAIT', 'confirmed', "
                "0, 1, 1, 'r', '1', 'APPROVED_FOR_RESEARCH', '1.1', '1.1', '1.0', ?, 1, '[]', "
                "'{}', '[]', NULL, NULL, '{}', '{}', NULL, NULL, NULL, '{}')",
                (
                    "e" * 64,
                    first.run_id,
                    ev0.instrument_key,
                    ev0.bar_start_utc,
                    ev0.bar_end_utc,
                    ev0.signal_timestamp_utc,
                    ev0.data_watermark_utc,
                    ev0.config_hash,
                ),
            )
    finally:
        raw.close()

    # Read-only store reads cleanly and refuses appends.
    with SQLiteSignalStore(db_path, read_only=True) as ro:
        assert ro.get_event_payload(batch.events[0].signal_id) == batch.events[0].to_dict()
        with pytest.raises(SignalStoreError, match="read-only"):
            ro.append_batch(batch, recorded_at_utc="2026-07-01T04:30:00+00:00")

    # Unlinked supersedes_signal_id fails cleanly without creating partial rows.
    empty_db = tmp_path / "orphan_test.sqlite3"
    orphan_only = replace(
        batch,
        events=(batch.events[2],),  # expired event referencing missing buy0
        summary=replace(
            batch.summary,
            event_count=1,
            replay_digest=compute_replay_digest((batch.events[2],)),
        ),
    )
    with SQLiteSignalStore(empty_db) as store2:
        with pytest.raises(SignalStoreError, match="unknown signal_id"):
            store2.append_batch(orphan_only, recorded_at_utc="2026-07-01T04:30:00+00:00")
        assert store2.list_event_payloads() == ()

    # Repeated replay and prefix invariance across continuation, expiry, and invalidation.
    replay_again = evaluate_signal_batch(
        feats, dqs, config=cfg, close_prices=[105.0, 106.0, 107.0, 98.0]
    )
    assert replay_again.summary.replay_digest == batch.summary.replay_digest
    assert replay_again.events == batch.events
    for prefix_len in (1, 2, 3):
        prefix = evaluate_signal_batch(
            feats[:prefix_len],
            dqs[:prefix_len],
            config=cfg,
            close_prices=[105.0, 106.0, 107.0, 98.0][:prefix_len],
        )
        assert batch.events[: len(prefix.events)] == prefix.events
