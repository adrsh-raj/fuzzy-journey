"""Fail-closed corporate-action evaluation and retrospective/PIT adjustment engine.

Rules:
- Never mutates raw ``CanonicalCandle`` records or raw files.
- Only verified, unambiguous, non-conflicting ``STOCK_SPLIT``, ``BONUS_ISSUE``,
  and ``REVERSE_SPLIT`` events with matching instrument identity and explicit
  ``ex_date`` + positive finite ratio produce price/volume multipliers.
- ``RIGHTS_ISSUE``, ``MERGER``, ``DEMERGER``, ``CASH_DIVIDEND``,
  ``SPECIAL_DIVIDEND``, ``IDENTITY_CHANGE``, and ``OTHER`` fail closed (never
  approximated with a split-like factor or naive cash subtraction).
- ``policy_mode="point_in_time"`` excludes any event without ``known_at_utc`` or
  with ``known_at_utc > as_of_utc`` to prevent future-information leakage.
- ``strict=True`` (default) blocks production of a derived adjusted series
  whenever an unresolved, conflicting, or unsupported event affects the window
  (except cash/special dividends when caller only requests
  ``SPLIT_BONUS_ADJUSTED``, which leaves dividends explicitly unadjusted and
  documented!).
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fuzzy_journey.data.canonical.models import CanonicalCandle
from fuzzy_journey.data.corporate_actions.models import (
    ADJUSTMENT_MANIFEST_SCHEMA_VERSION,
    ADJUSTMENT_POLICY_VERSION,
    AdjustedCandle,
    AdjustedSeriesResult,
    AdjustmentFactorEntry,
    AdjustmentManifest,
    AdjustmentPolicyError,
    CorporateActionEvent,
    CorporateActionType,
    EventResolutionStatus,
    PriceBasis,
    resolve_price_basis,
)
from fuzzy_journey.data.ingestion.pipeline import write_manifest_artifact

CALCULATION_VERSION = "1.0"
_SUPPORTED_SPLIT_BONUS = frozenset(
    {
        CorporateActionType.STOCK_SPLIT,
        CorporateActionType.BONUS_ISSUE,
        CorporateActionType.REVERSE_SPLIT,
    }
)
_DIVIDEND_TYPES = frozenset(
    {
        CorporateActionType.CASH_DIVIDEND,
        CorporateActionType.SPECIAL_DIVIDEND,
    }
)


def _parse_utc(raw: str, name: str) -> datetime:
    normalized = raw.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise AdjustmentPolicyError(f"{name} must be timezone-aware UTC (+00:00).")
    return parsed


def _compute_split_bonus_factor(
    event: CorporateActionEvent,
) -> tuple[float, float, str, str]:
    """Compute exact (price_multiplier, volume_multiplier, formula, volume_treatment).

    Conventions (applied strictly to bars with ``exchange_local_date < ex_date``):
    - ``STOCK_SPLIT`` / ``REVERSE_SPLIT`` with ratio ``new:old``
      (``ratio_numerator=new_shares``, ``ratio_denominator=old_shares``):
      - 2:1 split => ``price_mult = 1/2 = 0.5``, ``vol_mult = 2/1 = 2.0``.
      - 1:5 reverse split => ``price_mult = 5/1 = 5.0``, ``vol_mult = 1/5 = 0.2``.
    - ``BONUS_ISSUE`` with ratio ``bonus:held``
      (``ratio_numerator=bonus_shares``, ``ratio_denominator=held_shares``):
      - 1:1 bonus => ``held / (held + bonus) = 0.5``, ``vol_mult = 2.0``.
    """
    if event.ratio_numerator is None or event.ratio_denominator is None:
        raise AdjustmentPolicyError(f"Event {event.event_id!r} missing split/bonus ratio.")
    num = float(event.ratio_numerator)
    den = float(event.ratio_denominator)
    if event.normalized_type == CorporateActionType.BONUS_ISSUE:
        total_new = den + num
        price_mult = den / total_new
        vol_mult = total_new / den
        formula = f"held/(held+bonus) = {den:g}/({den:g}+{num:g})"
    else:
        price_mult = den / num
        vol_mult = num / den
        formula = f"old/new = {den:g}/{num:g}"
    if not (
        math.isfinite(price_mult)
        and price_mult > 0.0
        and math.isfinite(vol_mult)
        and vol_mult > 0.0
    ):
        raise AdjustmentPolicyError(f"Non-finite factor computed for event {event.event_id!r}.")
    return price_mult, vol_mult, formula, "inverse_of_price_factor"


def _event_dedup_key(event: CorporateActionEvent) -> tuple[str, str, str | None]:
    return (
        event.instrument_key,
        event.normalized_type.value,
        event.ex_date.isoformat() if event.ex_date else None,
    )


def derive_adjusted_series(
    candles: Sequence[CanonicalCandle],
    events: Sequence[CorporateActionEvent],
    *,
    instrument_key: str,
    isin: str,
    source_raw_manifest_ref: str,
    source_raw_series_sha256: str,
    policy_mode: str = "retrospective",
    as_of_utc: str | None = None,
    target_basis: PriceBasis = PriceBasis.SPLIT_BONUS_ADJUSTED,
    strict: bool = True,
    allow_unconfirmed_source: bool = False,
    created_at_utc: str | None = None,
    identity_mapping_notes: str = "Direct NSE_EQ|ISIN match required.",
) -> AdjustedSeriesResult:
    """Derive a separate adjusted series with a full fail-closed ``AdjustmentManifest``.

    Raw ``candles`` are never mutated.
    """
    if policy_mode not in {"retrospective", "point_in_time"}:
        raise AdjustmentPolicyError(
            f"policy_mode must be 'retrospective' or 'point_in_time' (got {policy_mode!r})."
        )
    if target_basis not in {PriceBasis.SPLIT_BONUS_ADJUSTED}:
        raise AdjustmentPolicyError(
            "Only target_basis=SPLIT_BONUS_ADJUSTED is currently supported "
            f"(got {target_basis!r}); dividend/total-return adjustment methodology is not "
            "verified or enabled."
        )
    as_of_dt: datetime | None = None
    norm_as_of: str | None = None
    if policy_mode == "point_in_time":
        if as_of_utc is None:
            raise AdjustmentPolicyError("point_in_time mode requires an explicit as_of_utc.")
        as_of_dt = _parse_utc(as_of_utc, "as_of_utc")
        norm_as_of = as_of_dt.isoformat()
    elif as_of_utc is not None:
        raise AdjustmentPolicyError(
            "as_of_utc must only be supplied with policy_mode='point_in_time'."
        )

    created_ts = created_at_utc if created_at_utc is not None else datetime.now(UTC).isoformat()
    created_ts = _parse_utc(created_ts, "created_at_utc").isoformat()

    if not candles:
        manifest = AdjustmentManifest(
            schema_version=ADJUSTMENT_MANIFEST_SCHEMA_VERSION,
            adjustment_policy_version=ADJUSTMENT_POLICY_VERSION,
            calculation_version=CALCULATION_VERSION,
            created_at_utc=created_ts,
            instrument_key=instrument_key,
            isin=isin.upper(),
            identity_mapping_notes=identity_mapping_notes,
            source_raw_manifest_ref=source_raw_manifest_ref,
            source_raw_series_sha256=source_raw_series_sha256,
            price_basis_before=PriceBasis.UNCONFIRMED.value,
            price_basis_after=target_basis.value,
            policy_mode=policy_mode,
            as_of_utc=norm_as_of,
            status="NO_SUPPORTED_EVENTS",
            events_evaluated=(),
            unresolved_assumptions=("No input candles provided.",),
        )
        return AdjustedSeriesResult(candles=(), manifest=manifest)

    seen_bases = {resolve_price_basis(c.corporate_action_adjustment_status) for c in candles}
    if len(seen_bases) != 1:
        raise AdjustmentPolicyError(
            f"Mixed price bases in input series: {sorted(b.value for b in seen_bases)}."
        )
    basis_before = next(iter(seen_bases))
    if basis_before not in {PriceBasis.RAW_UNADJUSTED, PriceBasis.UNCONFIRMED}:
        raise AdjustmentPolicyError(
            f"Refusing to re-adjust series whose starting price_basis is {basis_before.value!r}."
        )
    for c in candles:
        if c.instrument_key != instrument_key:
            raise AdjustmentPolicyError(
                f"Input candle instrument_key {c.instrument_key!r} does not match "
                f"{instrument_key!r}."
            )

    min_date = min(c.exchange_local_date for c in candles)
    max_date = max(c.exchange_local_date for c in candles)
    unresolved_notes: list[str] = []
    effective_target_basis = target_basis
    if basis_before == PriceBasis.UNCONFIRMED:
        unresolved_notes.append(
            "Source raw series adjustment status is UNCONFIRMED; provider docs do not specify "
            "whether Upstox V3 historical candles are pre-adjusted."
        )
        if not allow_unconfirmed_source:
            manifest = AdjustmentManifest(
                schema_version=ADJUSTMENT_MANIFEST_SCHEMA_VERSION,
                adjustment_policy_version=ADJUSTMENT_POLICY_VERSION,
                calculation_version=CALCULATION_VERSION,
                created_at_utc=created_ts,
                instrument_key=instrument_key,
                isin=isin.upper(),
                identity_mapping_notes=identity_mapping_notes,
                source_raw_manifest_ref=source_raw_manifest_ref,
                source_raw_series_sha256=source_raw_series_sha256,
                price_basis_before=basis_before.value,
                price_basis_after=PriceBasis.UNCONFIRMED.value,
                policy_mode=policy_mode,
                as_of_utc=norm_as_of,
                status="BLOCKED",
                events_evaluated=(),
                unresolved_assumptions=tuple(
                    [
                        *unresolved_notes,
                        "UNCONFIRMED_SOURCE_BASIS: refusing to emit SPLIT_BONUS_ADJUSTED output "
                        "without confirmed RAW_UNADJUSTED input or allow_unconfirmed_source=True.",
                    ]
                ),
            )
            return AdjustedSeriesResult(candles=(), manifest=manifest)
        # Never promote an UNCONFIRMED raw series into a confirmed adjusted label.
        effective_target_basis = PriceBasis.UNCONFIRMED

    # Deduplicate and detect conflicting source deliveries for the same logical event.
    grouped_events: dict[tuple[str, str, str | None], list[CorporateActionEvent]] = defaultdict(
        list
    )
    entries: list[AdjustmentFactorEntry] = []
    active_events: list[tuple[CorporateActionEvent, float, float]] = []
    blocked_reasons: list[str] = []

    target_isin = isin.upper()
    for ev in events:
        if ev.instrument_key != instrument_key or ev.isin.upper() != target_isin:
            entries.append(
                AdjustmentFactorEntry(
                    event_id=ev.event_id,
                    source_native_type=ev.source_native_type,
                    normalized_type=ev.normalized_type.value,
                    ex_date=ev.ex_date.isoformat() if ev.ex_date else None,
                    effective_date=ev.effective_date.isoformat() if ev.effective_date else None,
                    status=EventResolutionStatus.IDENTITY_MISMATCH.value,
                    price_multiplier=None,
                    volume_multiplier=None,
                    formula=None,
                    direction=None,
                    volume_treatment="none",
                    ratio_numerator=ev.ratio_numerator,
                    ratio_denominator=ev.ratio_denominator,
                    cash_amount=ev.cash_amount,
                    source_url=ev.source_url,
                    source_sha256=ev.source_sha256,
                    retrieved_at_utc=ev.retrieved_at_utc,
                    reason=(
                        f"Identity mismatch: event has ({ev.instrument_key}, {ev.isin}), "
                        f"expected ({instrument_key}, {target_isin})."
                    ),
                )
            )
            blocked_reasons.append(f"IDENTITY_MISMATCH:{ev.event_id}")
            continue

        if policy_mode == "point_in_time":
            if as_of_dt is None:
                raise AdjustmentPolicyError("point_in_time mode requires as_of_utc.")
            if ev.known_at_utc is None or _parse_utc(ev.known_at_utc, "known_at_utc") > as_of_dt:
                entries.append(
                    AdjustmentFactorEntry(
                        event_id=ev.event_id,
                        source_native_type=ev.source_native_type,
                        normalized_type=ev.normalized_type.value,
                        ex_date=ev.ex_date.isoformat() if ev.ex_date else None,
                        effective_date=ev.effective_date.isoformat() if ev.effective_date else None,
                        status=EventResolutionStatus.EXCLUDED_POINT_IN_TIME.value,
                        price_multiplier=None,
                        volume_multiplier=None,
                        formula=None,
                        direction=None,
                        volume_treatment="none",
                        ratio_numerator=ev.ratio_numerator,
                        ratio_denominator=ev.ratio_denominator,
                        cash_amount=ev.cash_amount,
                        source_url=ev.source_url,
                        source_sha256=ev.source_sha256,
                        retrieved_at_utc=ev.retrieved_at_utc,
                        reason=f"Event not known as of point-in-time cutoff {norm_as_of}.",
                    )
                )
                continue

        grouped_events[_event_dedup_key(ev)].append(ev)

    for key in sorted(grouped_events, key=lambda k: (k[2] or "", k[1], k[0])):
        bucket = grouped_events[key]
        first = bucket[0]
        distinct_terms = {ev.canonical_terms() for ev in bucket}
        if len(distinct_terms) > 1:
            for ev in bucket:
                entries.append(
                    AdjustmentFactorEntry(
                        event_id=ev.event_id,
                        source_native_type=ev.source_native_type,
                        normalized_type=ev.normalized_type.value,
                        ex_date=ev.ex_date.isoformat() if ev.ex_date else None,
                        effective_date=ev.effective_date.isoformat() if ev.effective_date else None,
                        status=EventResolutionStatus.CONFLICTING.value,
                        price_multiplier=None,
                        volume_multiplier=None,
                        formula=None,
                        direction=None,
                        volume_treatment="none",
                        ratio_numerator=ev.ratio_numerator,
                        ratio_denominator=ev.ratio_denominator,
                        cash_amount=ev.cash_amount,
                        source_url=ev.source_url,
                        source_sha256=ev.source_sha256,
                        retrieved_at_utc=ev.retrieved_at_utc,
                        reason="Conflicting source terms for the same logical corporate action.",
                    )
                )
            blocked_reasons.append(f"CONFLICTING_EVENT:{key[1]}:{key[2]}")
            continue

        for dup in bucket[1:]:
            entries.append(
                AdjustmentFactorEntry(
                    event_id=dup.event_id,
                    source_native_type=dup.source_native_type,
                    normalized_type=dup.normalized_type.value,
                    ex_date=dup.ex_date.isoformat() if dup.ex_date else None,
                    effective_date=dup.effective_date.isoformat() if dup.effective_date else None,
                    status=EventResolutionStatus.DUPLICATE_UNCHANGED.value,
                    price_multiplier=None,
                    volume_multiplier=None,
                    formula=None,
                    direction=None,
                    volume_treatment="none",
                    ratio_numerator=dup.ratio_numerator,
                    ratio_denominator=dup.ratio_denominator,
                    cash_amount=dup.cash_amount,
                    source_url=dup.source_url,
                    source_sha256=dup.source_sha256,
                    retrieved_at_utc=dup.retrieved_at_utc,
                    reason=f"Identical duplicate of event {first.event_id}; provenance retained.",
                )
            )

        if first.normalized_type in _DIVIDEND_TYPES:
            entries.append(
                AdjustmentFactorEntry(
                    event_id=first.event_id,
                    source_native_type=first.source_native_type,
                    normalized_type=first.normalized_type.value,
                    ex_date=first.ex_date.isoformat() if first.ex_date else None,
                    effective_date=first.effective_date.isoformat()
                    if first.effective_date
                    else None,
                    status=EventResolutionStatus.UNSUPPORTED.value,
                    price_multiplier=None,
                    volume_multiplier=None,
                    formula=None,
                    direction=None,
                    volume_treatment="none",
                    ratio_numerator=first.ratio_numerator,
                    ratio_denominator=first.ratio_denominator,
                    cash_amount=first.cash_amount,
                    source_url=first.source_url,
                    source_sha256=first.source_sha256,
                    retrieved_at_utc=first.retrieved_at_utc,
                    reason=(
                        "Cash/special dividend left unadjusted under SPLIT_BONUS_ADJUSTED policy; "
                        "total-return adjustment requires separately verified methodology."
                    ),
                )
            )
            unresolved_notes.append(f"Dividend event {first.event_id} left unadjusted.")
            continue

        if first.normalized_type not in _SUPPORTED_SPLIT_BONUS:
            entries.append(
                AdjustmentFactorEntry(
                    event_id=first.event_id,
                    source_native_type=first.source_native_type,
                    normalized_type=first.normalized_type.value,
                    ex_date=first.ex_date.isoformat() if first.ex_date else None,
                    effective_date=first.effective_date.isoformat()
                    if first.effective_date
                    else None,
                    status=EventResolutionStatus.UNSUPPORTED.value,
                    price_multiplier=None,
                    volume_multiplier=None,
                    formula=None,
                    direction=None,
                    volume_treatment="none",
                    ratio_numerator=first.ratio_numerator,
                    ratio_denominator=first.ratio_denominator,
                    cash_amount=first.cash_amount,
                    source_url=first.source_url,
                    source_sha256=first.source_sha256,
                    retrieved_at_utc=first.retrieved_at_utc,
                    reason=(
                        f"Event type {first.normalized_type.value!r} requires a dedicated "
                        "verified methodology (never approximated by a split-like ratio)."
                    ),
                )
            )
            blocked_reasons.append(
                f"UNSUPPORTED_EVENT:{first.normalized_type.value}:{first.event_id}"
            )
            continue

        if (
            not first.verified
            or first.ex_date is None
            or first.ratio_numerator is None
            or first.ratio_denominator is None
        ):
            entries.append(
                AdjustmentFactorEntry(
                    event_id=first.event_id,
                    source_native_type=first.source_native_type,
                    normalized_type=first.normalized_type.value,
                    ex_date=first.ex_date.isoformat() if first.ex_date else None,
                    effective_date=first.effective_date.isoformat()
                    if first.effective_date
                    else None,
                    status=EventResolutionStatus.UNCONFIRMED.value,
                    price_multiplier=None,
                    volume_multiplier=None,
                    formula=None,
                    direction=None,
                    volume_treatment="none",
                    ratio_numerator=first.ratio_numerator,
                    ratio_denominator=first.ratio_denominator,
                    cash_amount=first.cash_amount,
                    source_url=first.source_url,
                    source_sha256=first.source_sha256,
                    retrieved_at_utc=first.retrieved_at_utc,
                    reason="Event lacks verification, ex_date, or positive finite ratio.",
                )
            )
            blocked_reasons.append(f"UNCONFIRMED_EVENT:{first.event_id}")
            continue

        price_mult, vol_mult, formula, vol_treatment = _compute_split_bonus_factor(first)
        entries.append(
            AdjustmentFactorEntry(
                event_id=first.event_id,
                source_native_type=first.source_native_type,
                normalized_type=first.normalized_type.value,
                ex_date=first.ex_date.isoformat(),
                effective_date=first.effective_date.isoformat() if first.effective_date else None,
                status=EventResolutionStatus.VERIFIED_SUPPORTED.value,
                price_multiplier=price_mult,
                volume_multiplier=vol_mult,
                formula=formula,
                direction="multiply_bars_strictly_before_ex_date",
                volume_treatment=vol_treatment,
                ratio_numerator=first.ratio_numerator,
                ratio_denominator=first.ratio_denominator,
                cash_amount=first.cash_amount,
                source_url=first.source_url,
                source_sha256=first.source_sha256,
                retrieved_at_utc=first.retrieved_at_utc,
                reason="Verified split/bonus factor applied to pre-ex-date history only.",
            )
        )
        if first.ex_date.isoformat() > min_date:
            active_events.append((first, price_mult, vol_mult))

    if blocked_reasons and strict:
        unresolved_notes.extend(blocked_reasons)
        manifest = AdjustmentManifest(
            schema_version=ADJUSTMENT_MANIFEST_SCHEMA_VERSION,
            adjustment_policy_version=ADJUSTMENT_POLICY_VERSION,
            calculation_version=CALCULATION_VERSION,
            created_at_utc=created_ts,
            instrument_key=instrument_key,
            isin=target_isin,
            identity_mapping_notes=identity_mapping_notes,
            source_raw_manifest_ref=source_raw_manifest_ref,
            source_raw_series_sha256=source_raw_series_sha256,
            price_basis_before=basis_before.value,
            price_basis_after=target_basis.value,
            policy_mode=policy_mode,
            as_of_utc=norm_as_of,
            status="BLOCKED",
            events_evaluated=tuple(entries),
            unresolved_assumptions=tuple(unresolved_notes),
        )
        return AdjustedSeriesResult(candles=(), manifest=manifest)

    adjusted: list[AdjustedCandle] = []
    for candle in candles:
        cum_price = 1.0
        cum_vol = 1.0
        applied_ids: list[str] = []
        for ev, p_mult, v_mult in active_events:
            if ev.ex_date is None:
                raise AdjustmentPolicyError(f"Active event {ev.event_id!r} lacks ex_date.")
            if candle.exchange_local_date < ev.ex_date.isoformat():
                cum_price *= p_mult
                cum_vol *= v_mult
                applied_ids.append(ev.event_id)
        adjusted.append(
            AdjustedCandle(
                instrument_key=candle.instrument_key,
                bar_start_utc=candle.bar_start_utc,
                bar_end_utc=candle.bar_end_utc,
                exchange_local_date=candle.exchange_local_date,
                exchange_local_time=candle.exchange_local_time,
                session_class=candle.session_class,
                open=candle.open * cum_price,
                high=candle.high * cum_price,
                low=candle.low * cum_price,
                close=candle.close * cum_price,
                volume=candle.volume * cum_vol,
                cumulative_price_factor=cum_price,
                cumulative_volume_factor=cum_vol,
                price_basis=effective_target_basis,
                source_raw_sha256=candle.source_raw_sha256,
                source_record_index=candle.source_record_index,
                adjustment_policy_version=ADJUSTMENT_POLICY_VERSION,
                applied_event_ids=tuple(applied_ids),
            )
        )

    status = "APPLIED" if active_events else "NO_SUPPORTED_EVENTS"
    if not active_events and any(
        ev.ex_date is not None and ev.ex_date.isoformat() <= max_date for ev in events
    ):
        unresolved_notes.append("No verified applicable split/bonus events affected candle dates.")
    manifest = AdjustmentManifest(
        schema_version=ADJUSTMENT_MANIFEST_SCHEMA_VERSION,
        adjustment_policy_version=ADJUSTMENT_POLICY_VERSION,
        calculation_version=CALCULATION_VERSION,
        created_at_utc=created_ts,
        instrument_key=instrument_key,
        isin=target_isin,
        identity_mapping_notes=identity_mapping_notes,
        source_raw_manifest_ref=source_raw_manifest_ref,
        source_raw_series_sha256=source_raw_series_sha256,
        price_basis_before=basis_before.value,
        price_basis_after=effective_target_basis.value,
        policy_mode=policy_mode,
        as_of_utc=norm_as_of,
        status=status,
        events_evaluated=tuple(entries),
        unresolved_assumptions=tuple(unresolved_notes),
    )
    return AdjustedSeriesResult(candles=tuple(adjusted), manifest=manifest)


def write_adjustment_manifest(manifest: AdjustmentManifest, output_path: Path) -> Path:
    """Persist a deterministic adjustment manifest JSON + detached SHA-256 sidecar."""
    return write_manifest_artifact(output_path, manifest.to_dict())
