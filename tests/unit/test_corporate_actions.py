"""Synthetic offline unit tests for Problem B corporate actions and feature price-basis gates.

ALL corporate-action events in this module are SYNTHETIC TEST FIXTURES.
They do NOT represent real NSE corporate actions or verified Upstox adjustment semantics.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from fuzzy_journey.data.canonical.models import CanonicalCandle
from fuzzy_journey.data.corporate_actions import (
    AdjustmentPolicyError,
    CorporateActionEvent,
    CorporateActionType,
    EventResolutionStatus,
    PriceBasis,
    derive_adjusted_series,
    write_adjustment_manifest,
)
from fuzzy_journey.features import (
    CORPORATE_ACTION_WARNING,
    FeatureInputError,
    SessionContext,
    compute_feature_batch,
)

IST = ZoneInfo("Asia/Kolkata")
KEY = "NSE_EQ|INE002A01018"
ISIN = "INE002A01018"
RAW_SHA = "a" * 64
EV_SHA = "b" * 64


def _candle(
    day: date,
    t: time = time(9, 15),
    *,
    close: float = 100.0,
    volume: int = 1000,
    adj_status: str = "raw_unadjusted",
    idx: int = 0,
) -> CanonicalCandle:
    start_ist = datetime.combine(day, t, tzinfo=IST)
    utc_start = start_ist.astimezone(UTC)
    return CanonicalCandle(
        exchange="NSE",
        segment="NSE_EQ",
        instrument_key=KEY,
        trading_symbol="SYNTH",
        interval="5m",
        bar_start_utc=utc_start.isoformat(),
        bar_end_utc=(utc_start + timedelta(minutes=5)).isoformat(),
        exchange_local_date=day.isoformat(),
        exchange_local_time=t.isoformat(),
        original_source_timestamp=start_ist.isoformat(),
        open=close,
        high=close + 1.0,
        low=max(0.01, close - 1.0),
        close=close,
        volume=volume,
        open_interest=0,
        session_class="continuous",
        session_classification_version="2.0",
        session_schedule_id="nse_eq_pre_cas_v2",
        cas_eligible_status="not_eligible",
        historical_cas_eligibility_status="NOT_APPLICABLE",
        provider="upstox",
        source_raw_sha256=RAW_SHA,
        source_record_index=idx,
        ingested_at_utc="2027-01-01T00:00:00+00:00",
        corporate_action_adjustment_status=adj_status,
        normalization_version="1.0",
    )


def _ev(
    event_id: str,
    ca_type: CorporateActionType,
    *,
    ex_date: date | None = date(2026, 7, 2),
    ratio_num: float | None = None,
    ratio_den: float | None = None,
    cash_amount: float | None = None,
    verified: bool = True,
    isin: str = ISIN,
    instrument_key: str = KEY,
    known_at_utc: str | None = "2026-06-15T00:00:00+00:00",
) -> CorporateActionEvent:
    return CorporateActionEvent(
        event_id=event_id,
        instrument_key=instrument_key,
        isin=isin,
        source_native_type=f"SYNTH_{ca_type.value.upper()}",
        normalized_type=ca_type,
        ex_date=ex_date,
        source_name="SYNTHETIC_TEST_FIXTURE",
        source_url="https://example.invalid/synthetic-event",
        source_sha256=EV_SHA,
        retrieved_at_utc="2027-01-01T00:00:00+00:00",
        known_at_utc=known_at_utc,
        ratio_numerator=ratio_num,
        ratio_denominator=ratio_den,
        cash_amount=cash_amount,
        verified=verified,
        evidence_notes="Synthetic test fixture only; not a real corporate action.",
    )


@pytest.mark.unit
def test_synthetic_split_2_to_1_and_bonus_1_to_1_and_raw_immutability(tmp_path: Path) -> None:
    raw = (
        _candle(date(2026, 7, 1), close=200.0, volume=100, idx=0),
        _candle(date(2026, 7, 2), close=100.0, volume=200, idx=1),
        _candle(date(2026, 7, 3), close=50.0, volume=400, idx=2),
    )
    split = _ev(
        "synth_split",
        CorporateActionType.STOCK_SPLIT,
        ex_date=date(2026, 7, 2),
        ratio_num=2,
        ratio_den=1,
    )
    bonus = _ev(
        "synth_bonus",
        CorporateActionType.BONUS_ISSUE,
        ex_date=date(2026, 7, 3),
        ratio_num=1,
        ratio_den=1,
    )

    res = derive_adjusted_series(
        raw,
        (split, bonus),
        instrument_key=KEY,
        isin=ISIN,
        source_raw_manifest_ref="manifests/synth.json",
        source_raw_series_sha256=RAW_SHA,
        created_at_utc="2027-01-01T00:00:00+00:00",
    )
    assert res.manifest.status == "APPLIED"
    assert res.manifest.price_basis_after == PriceBasis.SPLIT_BONUS_ADJUSTED.value
    # Day 1 precedes both split (0.5) and bonus (0.5) -> price * 0.25, volume * 4.0
    assert res.candles[0].close == pytest.approx(50.0)
    assert res.candles[0].volume == pytest.approx(400.0)
    # Day 2 precedes bonus (0.5) only -> price * 0.5, volume * 2.0
    assert res.candles[1].close == pytest.approx(50.0)
    assert res.candles[1].volume == pytest.approx(400.0)
    # Day 3 on ex-date -> factor 1.0
    assert res.candles[2].close == pytest.approx(50.0)
    assert res.candles[2].volume == pytest.approx(400.0)

    # Raw input candles remain completely untouched.
    assert raw[0].close == 200.0
    assert raw[0].volume == 100
    out_manifest = write_adjustment_manifest(res.manifest, tmp_path / "adj_manifest.json")
    assert out_manifest.with_suffix(".json.sha256").is_file()
    assert "NOT cryptographic digital signatures" in res.manifest.integrity_note


@pytest.mark.unit
def test_unconfirmed_source_and_fail_closed_event_types() -> None:
    unconf = (_candle(date(2026, 7, 1), adj_status="unconfirmed"),)
    blocked_src = derive_adjusted_series(
        unconf,
        (),
        instrument_key=KEY,
        isin=ISIN,
        source_raw_manifest_ref="manifests/synth.json",
        source_raw_series_sha256=RAW_SHA,
    )
    assert blocked_src.manifest.status == "BLOCKED"
    assert blocked_src.candles == ()
    assert blocked_src.manifest.price_basis_after == PriceBasis.UNCONFIRMED.value

    raw = (_candle(date(2026, 7, 1)), _candle(date(2026, 7, 3), idx=1))
    # Identity mismatch blocks adjustment.
    mismatch = _ev(
        "synth_bad_id",
        CorporateActionType.STOCK_SPLIT,
        ratio_num=2,
        ratio_den=1,
        isin="INE999A99999",
    )
    res_mm = derive_adjusted_series(
        raw,
        (mismatch,),
        instrument_key=KEY,
        isin=ISIN,
        source_raw_manifest_ref="m",
        source_raw_series_sha256=RAW_SHA,
    )
    assert res_mm.manifest.status == "BLOCKED"
    assert (
        res_mm.manifest.events_evaluated[0].status == EventResolutionStatus.IDENTITY_MISMATCH.value
    )

    # Conflicting source terms block adjustment.
    ev_a = _ev("dup_a", CorporateActionType.STOCK_SPLIT, ratio_num=2, ratio_den=1)
    ev_b = _ev("dup_b", CorporateActionType.STOCK_SPLIT, ratio_num=5, ratio_den=1)
    res_conf = derive_adjusted_series(
        raw,
        (ev_a, ev_b),
        instrument_key=KEY,
        isin=ISIN,
        source_raw_manifest_ref="m",
        source_raw_series_sha256=RAW_SHA,
    )
    assert res_conf.manifest.status == "BLOCKED"
    assert all(
        e.status == EventResolutionStatus.CONFLICTING.value
        for e in res_conf.manifest.events_evaluated
    )

    # Identical duplicate retains provenance and still applies once.
    ev_dup = _ev("dup_same", CorporateActionType.STOCK_SPLIT, ratio_num=2, ratio_den=1)
    res_dup = derive_adjusted_series(
        raw,
        (ev_a, ev_dup),
        instrument_key=KEY,
        isin=ISIN,
        source_raw_manifest_ref="m",
        source_raw_series_sha256=RAW_SHA,
    )
    assert res_dup.manifest.status == "APPLIED"
    assert res_dup.candles[0].close == pytest.approx(50.0)
    assert any(
        e.status == EventResolutionStatus.DUPLICATE_UNCHANGED.value
        for e in res_dup.manifest.events_evaluated
    )

    # Rights, merger, demerger fail closed.
    for unsupported in (
        CorporateActionType.RIGHTS_ISSUE,
        CorporateActionType.MERGER,
        CorporateActionType.DEMERGER,
    ):
        res_u = derive_adjusted_series(
            raw,
            (_ev(f"u_{unsupported.value}", unsupported, ratio_num=1, ratio_den=2),),
            instrument_key=KEY,
            isin=ISIN,
            source_raw_manifest_ref="m",
            source_raw_series_sha256=RAW_SHA,
        )
        assert res_u.manifest.status == "BLOCKED"
        assert res_u.candles == ()

    # Cash dividend stays unadjusted (NOT subtracted from price!).
    div = _ev("synth_div", CorporateActionType.CASH_DIVIDEND, cash_amount=5.5)
    res_div = derive_adjusted_series(
        raw,
        (div,),
        instrument_key=KEY,
        isin=ISIN,
        source_raw_manifest_ref="m",
        source_raw_series_sha256=RAW_SHA,
    )
    assert res_div.manifest.status == "NO_SUPPORTED_EVENTS"
    assert res_div.candles[0].close == 100.0
    assert res_div.manifest.events_evaluated[0].status == EventResolutionStatus.UNSUPPORTED.value

    # Dividend/total-return target basis disabled until verified.
    with pytest.raises(AdjustmentPolicyError):
        derive_adjusted_series(
            raw,
            (div,),
            instrument_key=KEY,
            isin=ISIN,
            source_raw_manifest_ref="m",
            source_raw_series_sha256=RAW_SHA,
            target_basis=PriceBasis.TOTAL_RETURN,
        )


@pytest.mark.unit
def test_point_in_time_excludes_future_known_corporate_action() -> None:
    raw = (_candle(date(2026, 7, 1), close=200.0, idx=0),)
    future_ev = _ev(
        "synth_future",
        CorporateActionType.STOCK_SPLIT,
        ex_date=date(2026, 7, 2),
        ratio_num=2,
        ratio_den=1,
        known_at_utc="2026-07-02T00:00:00+00:00",
    )
    pit = derive_adjusted_series(
        raw,
        (future_ev,),
        instrument_key=KEY,
        isin=ISIN,
        source_raw_manifest_ref="m",
        source_raw_series_sha256=RAW_SHA,
        policy_mode="point_in_time",
        as_of_utc="2026-07-01T10:00:00+00:00",
    )
    assert pit.manifest.status == "NO_SUPPORTED_EVENTS"
    assert pit.candles[0].close == 200.0
    assert (
        pit.manifest.events_evaluated[0].status
        == EventResolutionStatus.EXCLUDED_POINT_IN_TIME.value
    )


@pytest.mark.unit
def test_synthetic_reverse_split_1_to_5() -> None:
    raw = (
        _candle(date(2026, 7, 1), close=10.0, volume=1000, idx=0),
        _candle(date(2026, 7, 2), close=50.0, volume=200, idx=1),
    )
    rev = _ev(
        "synth_rev",
        CorporateActionType.REVERSE_SPLIT,
        ex_date=date(2026, 7, 2),
        ratio_num=1,
        ratio_den=5,
    )
    res = derive_adjusted_series(
        raw,
        (rev,),
        instrument_key=KEY,
        isin=ISIN,
        source_raw_manifest_ref="m",
        source_raw_series_sha256=RAW_SHA,
    )
    assert res.manifest.status == "APPLIED"
    assert res.candles[0].close == pytest.approx(50.0)
    assert res.candles[0].volume == pytest.approx(200.0)
    assert res.candles[1].close == pytest.approx(50.0)
    assert res.candles[1].volume == pytest.approx(200.0)


@pytest.mark.unit
def test_feature_engine_price_basis_contract_and_discontinuity_guard() -> None:
    unconf = (_candle(date(2026, 7, 1), adj_status="unconfirmed"),)
    res_unconf = compute_feature_batch(unconf)
    assert res_unconf.records[0].price_basis == "UNCONFIRMED"
    assert res_unconf.summary.price_basis == "UNCONFIRMED"
    assert CORPORATE_ACTION_WARNING in res_unconf.summary.warnings

    # Incompatible required price basis rejected.
    ctx_strict = SessionContext(allowed_price_bases=frozenset({"SPLIT_BONUS_ADJUSTED"}))
    with pytest.raises(FeatureInputError, match="allowed_price_bases"):
        compute_feature_batch(unconf, session_context=ctx_strict)

    # Unknown price basis rejected.
    bad_basis = (_candle(date(2026, 7, 1), adj_status="mystery_adjusted"),)
    with pytest.raises(FeatureInputError, match="Unknown corporate-action price basis"):
        compute_feature_batch(bad_basis)

    # Mixed price bases rejected.
    mixed = (
        _candle(date(2026, 7, 1), time(9, 15), adj_status="raw_unadjusted", idx=0),
        _candle(date(2026, 7, 1), time(9, 20), adj_status="split_bonus_adjusted", idx=1),
    )
    with pytest.raises(FeatureInputError, match="mixed"):
        compute_feature_batch(mixed)

    # Crossing a declared corporate-action ex-date on unadjusted series is blocked.
    cross = (
        _candle(date(2026, 7, 1), close=200.0, adj_status="raw_unadjusted", idx=0),
        _candle(date(2026, 7, 2), close=100.0, adj_status="raw_unadjusted", idx=1),
    )
    ctx_ca = SessionContext(corporate_action_ex_dates=frozenset({date(2026, 7, 2)}))
    with pytest.raises(FeatureInputError, match="unhandled corporate-action ex-date"):
        compute_feature_batch(cross, session_context=ctx_ca)
