"""Unified raw-artifact normalizer for NIFTY 50 equities and NSE_INDEX|Nifty 50 (v2.0).

Reuses the exact repository session schedules and validation invariants:
- Equities: ``CompositeCalendarResolver`` / ``resolve_session_schedule`` with
  conservative unconfirmed CAS classification (never asserts current BOD
  ``cas_eligible`` as historical eligibility).
- Index: ``resolve_index_session_schedule`` with nullable volume and OI (provider
  zero placeholders become ``None`` with explicit availability metadata — never
  fabricated zero share volume).
- Corrupt rows (OHLC inequalities, off-grid, naive timestamp, out-of-range,
  duplicate conflicts) are quarantined verbatim while valid sibling rows survive.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from fuzzy_journey.data.models import (
    INDEX_VOLUME_OBSERVED_POSITIVE,
    INDEX_VOLUME_OMITTED,
    INDEX_VOLUME_PROVIDER_ZERO_PLACEHOLDER,
)
from fuzzy_journey.data.storage.nifty50_store import (
    INSTRUMENT_KIND_EQUITY,
    INSTRUMENT_KIND_INDEX,
    NIFTY50_CANONICAL_SCHEMA_VERSION,
    CanonicalCandleV2,
    QuarantineRecordV2,
)
from fuzzy_journey.data.validation.candles import DEFAULT_EXCHANGE_TIMEZONE
from fuzzy_journey.data.validation.completeness import CalendarView
from fuzzy_journey.data.validation.schedules import (
    NIFTY50_INDEX_SESSION_SCHEDULE_VERSION,
    SESSION_CLASS_UNCLASSIFIED_EXTENDED,
    SESSION_CLASSIFICATION_VERSION,
    classify_bar_time,
    resolve_index_session_schedule,
    resolve_session_schedule,
)

NORMALIZATION_VERSION_V2 = "2.0"
_IST = ZoneInfo(DEFAULT_EXCHANGE_TIMEZONE)


@dataclass(frozen=True)
class V2NormalizationResult:
    """In-memory normalized batch ready for atomic v2 canonical persistence."""

    accepted: tuple[CanonicalCandleV2, ...]
    quarantine: tuple[QuarantineRecordV2, ...]
    raw_payload_by_index: dict[int, str]
    total_input_records: int
    raw_sha256: str


def _is_valid_price(val: object) -> bool:
    return (
        not isinstance(val, bool)
        and isinstance(val, (int, float))
        and math.isfinite(float(val))
        and float(val) > 0.0
    )


def _normalize_raw_v2(
    raw_body: bytes,
    *,
    instrument_kind: str,
    instrument_key: str,
    trading_symbol: str | None,
    provider: str,
    interval: str,
    from_date: date | None,
    to_date: date | None,
    ingested_at_utc: str,
    calendar: CalendarView | None = None,
    corporate_action_adjustment_status: str = "unconfirmed",
    expected_raw_sha256: str | None = None,
) -> V2NormalizationResult:
    if instrument_kind not in {INSTRUMENT_KIND_EQUITY, INSTRUMENT_KIND_INDEX}:
        raise ValueError(f"Unsupported instrument_kind {instrument_kind!r}.")
    if interval != "5m":
        raise ValueError("Only '5m' interval is supported.")

    actual_sha = hashlib.sha256(raw_body).hexdigest()
    if expected_raw_sha256 is not None and actual_sha != expected_raw_sha256.lower():
        raise ValueError("Raw artifact SHA-256 mismatch during v2 normalization.")

    payload = json.loads(
        raw_body.decode("utf-8"),
        parse_constant=lambda tok: (_ for _ in ()).throw(ValueError(f"Invalid JSON {tok}")),
    )
    if not isinstance(payload, dict) or payload.get("status") != "success":
        raise ValueError("Historical response must be a JSON object with status='success'.")
    raw_candles = payload.get("data", {}).get("candles")
    if not isinstance(raw_candles, list):
        raise ValueError("Historical response missing data.candles array.")

    segment = "NSE_EQ" if instrument_kind == INSTRUMENT_KIND_EQUITY else "NSE_INDEX"
    raw_payload_by_index: dict[int, str] = {}
    parsed_candidates: list[tuple[int, str, CanonicalCandleV2]] = []
    quarantine: list[QuarantineRecordV2] = []
    by_bar_start: dict[str, list[tuple[int, str, CanonicalCandleV2]]] = defaultdict(list)

    for idx, row in enumerate(raw_candles):
        raw_json = json.dumps(row, separators=(",", ":"), allow_nan=False)
        raw_payload_by_index[idx] = raw_json
        reasons: list[str] = []
        messages: list[str] = []
        orig_ts: str | None = None
        bar_start_utc: str | None = None
        local_date_s: str | None = None
        local_time_s: str | None = None

        min_len = 6 if instrument_kind == INSTRUMENT_KIND_EQUITY else 5
        if not isinstance(row, list) or len(row) < min_len:
            reasons.append("MALFORMED_ROW")
            messages.append(f"Row must be a list of length >= {min_len}.")
        else:
            raw_ts = row[0]
            if not isinstance(raw_ts, str) or not raw_ts.strip():
                reasons.append("INVALID_TIMESTAMP")
                messages.append("Timestamp must be a non-empty string.")
            else:
                orig_ts = raw_ts.strip()
                try:
                    dt = datetime.fromisoformat(orig_ts.replace("Z", "+00:00"))
                except ValueError:
                    dt = None
                if dt is None:
                    reasons.append("UNPARSEABLE_TIMESTAMP")
                    messages.append("Timestamp is not valid ISO 8601.")
                elif dt.tzinfo is None or dt.utcoffset() is None:
                    reasons.append("MISSING_TIMEZONE")
                    messages.append("Timestamp lacks timezone offset.")
                else:
                    dt_utc = dt.astimezone(UTC)
                    dt_ist = dt.astimezone(_IST)
                    bar_start_utc = dt_utc.isoformat()
                    local_date_s = dt_ist.date().isoformat()
                    local_time_s = dt_ist.time().isoformat()
                    if dt_ist.minute % 5 != 0 or dt_ist.second != 0 or dt_ist.microsecond != 0:
                        reasons.append("OFF_INTERVAL_BOUNDARY")
                        messages.append("Timestamp is not aligned to the 5-minute grid.")
                    if from_date is not None and dt_ist.date() < from_date:
                        reasons.append("OUT_OF_REQUEST_RANGE")
                        messages.append(
                            f"Bar date {local_date_s} precedes {from_date.isoformat()}."
                        )
                    if to_date is not None and dt_ist.date() > to_date:
                        reasons.append("OUT_OF_REQUEST_RANGE")
                        messages.append(f"Bar date {local_date_s} exceeds {to_date.isoformat()}.")

            o_raw, h_raw, l_raw, c_raw = row[1], row[2], row[3], row[4]
            prices_ok = all(_is_valid_price(x) for x in (o_raw, h_raw, l_raw, c_raw))
            if not prices_ok:
                reasons.append("INVALID_PRICE")
                messages.append("OHLC prices must be finite positive numbers.")
            else:
                o_f, h_f, l_f, c_f = float(o_raw), float(h_raw), float(l_raw), float(c_raw)
                if h_f < max(o_f, c_f):
                    reasons.append("HIGH_BELOW_OPEN_CLOSE")
                    messages.append("high < max(open, close).")
                if l_f > min(o_f, c_f):
                    reasons.append("LOW_ABOVE_OPEN_CLOSE")
                    messages.append("low > min(open, close).")
                if h_f < l_f:
                    reasons.append("HIGH_BELOW_LOW")
                    messages.append("high < low.")

            vol_val: int | None = None
            vol_avail = "OBSERVED"
            oi_val: int | None = None
            oi_avail = INDEX_VOLUME_OMITTED
            extra_flags: list[str] = []

            if instrument_kind == INSTRUMENT_KIND_EQUITY:
                raw_vol = row[5]
                if isinstance(raw_vol, bool) or not isinstance(raw_vol, int) or raw_vol < 0:
                    reasons.append("INVALID_VOLUME")
                    messages.append("Equity volume must be a non-negative integer.")
                else:
                    vol_val = raw_vol
                if len(row) >= 7 and row[6] is not None:
                    raw_oi = row[6]
                    if isinstance(raw_oi, bool) or not isinstance(raw_oi, int) or raw_oi < 0:
                        reasons.append("INVALID_OPEN_INTEREST")
                        messages.append("open_interest must be a non-negative integer.")
                    else:
                        oi_val = raw_oi
                        oi_avail = "OBSERVED"
            else:
                raw_vol = row[5] if len(row) >= 6 else None
                if raw_vol is None:
                    vol_val = None
                    vol_avail = INDEX_VOLUME_OMITTED
                elif isinstance(raw_vol, bool) or not isinstance(raw_vol, int) or raw_vol < 0:
                    reasons.append("INVALID_VOLUME")
                    messages.append("Index volume must be null or non-negative integer.")
                elif raw_vol == 0:
                    vol_val = None
                    vol_avail = INDEX_VOLUME_PROVIDER_ZERO_PLACEHOLDER
                else:
                    vol_val = raw_vol
                    vol_avail = INDEX_VOLUME_OBSERVED_POSITIVE
                    extra_flags.append("UNEXPECTED_NONZERO_INDEX_VOLUME")

                raw_oi = row[6] if len(row) >= 7 else None
                if raw_oi is None:
                    oi_val = None
                    oi_avail = INDEX_VOLUME_OMITTED
                elif isinstance(raw_oi, bool) or not isinstance(raw_oi, int) or raw_oi < 0:
                    reasons.append("INVALID_OPEN_INTEREST")
                    messages.append("Index open_interest must be null or non-negative integer.")
                elif raw_oi == 0:
                    oi_val = None
                    oi_avail = INDEX_VOLUME_PROVIDER_ZERO_PLACEHOLDER
                else:
                    oi_val = raw_oi
                    oi_avail = INDEX_VOLUME_OBSERVED_POSITIVE
                    extra_flags.append("UNEXPECTED_NONZERO_INDEX_OI")

        if reasons or bar_start_utc is None or local_date_s is None or local_time_s is None:
            quarantine.append(
                QuarantineRecordV2(
                    instrument_kind=instrument_kind,
                    provider=provider,
                    source_raw_sha256=actual_sha,
                    source_record_index=idx,
                    normalization_version=NORMALIZATION_VERSION_V2,
                    schema_version=NIFTY50_CANONICAL_SCHEMA_VERSION,
                    instrument_key=instrument_key,
                    trading_symbol=trading_symbol,
                    interval=interval,
                    original_source_timestamp=orig_ts,
                    bar_start_utc=bar_start_utc,
                    exchange_local_date=local_date_s,
                    exchange_local_time=local_time_s,
                    outcome="quarantined",
                    reason_codes=tuple(sorted(set(reasons))),
                    validation_messages=tuple(messages),
                    raw_payload_json=raw_json,
                    ingested_at_utc=ingested_at_utc,
                )
            )
            continue

        bar_dt_ist = datetime.fromisoformat(bar_start_utc).astimezone(_IST)
        bar_date = bar_dt_ist.date()
        bar_time = bar_dt_ist.time()
        cal_day = calendar.resolve_day(bar_date) if calendar is not None else None

        if instrument_kind == INSTRUMENT_KIND_INDEX:
            special_bounds = None
            if (
                cal_day is not None
                and cal_day.is_trading_day
                and cal_day.schedule is not None
                and cal_day.day_type in {"special_session", "muhurat_session", "shortened_session"}
            ):
                special_bounds = (
                    cal_day.schedule.continuous_start,
                    cal_day.schedule.continuous_end,
                )
            sched = resolve_index_session_schedule(bar_date, special_session_bounds=special_bounds)
            sched_ver = NIFTY50_INDEX_SESSION_SCHEDULE_VERSION
            if cal_day is not None and not cal_day.is_trading_day and cal_day.is_verified:
                s_class = SESSION_CLASS_UNCLASSIFIED_EXTENDED
                extra_flags.append("BAR_ON_CLOSED_CALENDAR_DATE")
            elif (
                cal_day is not None
                and cal_day.day_type in {"special_session", "muhurat_session", "shortened_session"}
                and cal_day.continuous_slots_ist
                and bar_dt_ist in cal_day.continuous_slots_ist
            ):
                s_class = "continuous"
            else:
                s_class = classify_bar_time(bar_time, sched)
        else:
            if cal_day is not None and cal_day.schedule is not None:
                sched = cal_day.schedule
                if cal_day.continuous_slots_ist and bar_dt_ist in cal_day.continuous_slots_ist:
                    s_class = "continuous"
                else:
                    s_class = classify_bar_time(bar_time, sched)
            else:
                sched = resolve_session_schedule(bar_date, cas_eligible=None).schedule
                s_class = classify_bar_time(bar_time, sched)
            sched_ver = SESSION_CLASSIFICATION_VERSION

        if vol_val == 0 and instrument_kind == INSTRUMENT_KIND_EQUITY:
            extra_flags.append("ZERO_VOLUME_VALID")
        if orig_ts is not None and not orig_ts.endswith("+05:30"):
            extra_flags.append("NON_EXCHANGE_SOURCE_OFFSET")

        bar_end_utc = (datetime.fromisoformat(bar_start_utc) + timedelta(minutes=5)).isoformat()
        candle = CanonicalCandleV2(
            instrument_kind=instrument_kind,
            exchange="NSE",
            segment=segment,
            instrument_key=instrument_key,
            trading_symbol=trading_symbol,
            interval=interval,
            bar_start_utc=bar_start_utc,
            bar_end_utc=bar_end_utc,
            exchange_local_date=local_date_s,
            exchange_local_time=local_time_s,
            original_source_timestamp=orig_ts or bar_start_utc,
            open=float(row[1]),
            high=float(row[2]),
            low=float(row[3]),
            close=float(row[4]),
            volume=vol_val,
            open_interest=oi_val,
            volume_availability=vol_avail,
            oi_availability=oi_avail,
            session_class=s_class,
            session_classification_version=sched_ver,
            session_schedule_id=sched.schedule_id,
            provider=provider,
            source_raw_sha256=actual_sha,
            source_record_index=idx,
            ingested_at_utc=ingested_at_utc,
            corporate_action_adjustment_status=corporate_action_adjustment_status,
            normalization_version=NORMALIZATION_VERSION_V2,
            schema_version=NIFTY50_CANONICAL_SCHEMA_VERSION,
            quality_flags=tuple(sorted(set(extra_flags))),
        )
        entry = (idx, raw_json, candle)
        parsed_candidates.append(entry)
        by_bar_start[bar_start_utc].append(entry)

    # Deduplicate in-batch timestamps cleanly: identical -> keep earliest; differing -> quarantine.
    accepted: list[CanonicalCandleV2] = []
    for bar_start in sorted(by_bar_start):
        group = by_bar_start[bar_start]
        first_idx, _, first_candle = group[0]
        if len(group) == 1:
            accepted.append(first_candle)
            continue
        first_map = first_candle.equivalence_map()
        conflicting = any(item[2].equivalence_map() != first_map for item in group[1:])
        if not conflicting:
            accepted.append(first_candle)
        else:
            for c_idx, c_json, c_candle in group:
                quarantine.append(
                    QuarantineRecordV2(
                        instrument_kind=instrument_kind,
                        provider=provider,
                        source_raw_sha256=actual_sha,
                        source_record_index=c_idx,
                        normalization_version=NORMALIZATION_VERSION_V2,
                        schema_version=NIFTY50_CANONICAL_SCHEMA_VERSION,
                        instrument_key=instrument_key,
                        trading_symbol=trading_symbol,
                        interval=interval,
                        original_source_timestamp=c_candle.original_source_timestamp,
                        bar_start_utc=c_candle.bar_start_utc,
                        exchange_local_date=c_candle.exchange_local_date,
                        exchange_local_time=c_candle.exchange_local_time,
                        outcome="source_conflict",
                        reason_codes=("IN_BATCH_DUPLICATE_CONFLICT",),
                        validation_messages=(
                            f"Conflicting duplicate rows for {bar_start} (first idx={first_idx}).",
                        ),
                        raw_payload_json=c_json,
                        ingested_at_utc=ingested_at_utc,
                    )
                )

    return V2NormalizationResult(
        accepted=tuple(accepted),
        quarantine=tuple(quarantine),
        raw_payload_by_index=raw_payload_by_index,
        total_input_records=len(raw_candles),
        raw_sha256=actual_sha,
    )


normalize_raw_v2 = _normalize_raw_v2
