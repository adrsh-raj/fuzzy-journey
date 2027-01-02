#!/usr/bin/env python3
"""Read-only intraday 5-minute completeness & point-in-time audit for NIFTY 50 v2 DBs.

Reports coverage separately for:
(a) NSE_INDEX|Nifty 50
(b) Equity constituents strictly over their evidenced membership intervals
(c) Warm-up / out-of-index bars stored separately from in-index dates

Intraday guarantees:
- Compares expected 5-minute bar-start slots against actual canonical candles
  for every instrument and trading date in a single streaming SQL pass.
- Derives expected slots from explicit versioned calendar rules/windows
  (including Muhurat, Budget special sessions, and DR split sessions).
- Never silently treats unverified weekday fallback schedules as authoritative:
  dates are explicitly tagged ``VERIFIED``, ``PARTIAL``, or ``UNKNOWN``.
- On ``UNKNOWN`` dates (uncovered, pending, or fallback-only), ``expected_slots``
  is left empty and observed rows are surfaced separately under
  ``observed_on_unknown_dates``.
- Separates ``expected``, ``observed``, ``ambiguous_cas_observed``, ``missing``,
  ``extra``, ``off_grid``, and ``quarantined`` slot counts.
"""

from __future__ import annotations

import argparse
import csv
import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, time, timedelta
from pathlib import Path
from urllib.parse import quote

from fuzzy_journey.data.universes import load_nifty50_registry
from fuzzy_journey.data.validation.calendar import (
    CompositeCalendarResolver,
    ResolvedCalendarDay,
    TradingCalendarSnapshot,
    load_calendar_snapshot,
)
from fuzzy_journey.data.validation.schedules import (
    CAS_INITIAL_EFFECTIVE_DATE,
    resolve_index_session_schedule,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REGISTRY = REPO_ROOT / "configs" / "universes" / "nifty50_membership_2022_2027.json"
DEFAULT_CALENDARS: tuple[Path, ...] = (
    REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2022_v1_partial.json",
    REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2023_v2_partial.json",
    REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2024_v2_partial.json",
    REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2025_v1_partial.json",
    REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2026_v2.json",
    REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2027_v1_partial.json",
)

COVERAGE_VERIFIED = "VERIFIED"
COVERAGE_PARTIAL = "PARTIAL"
COVERAGE_UNKNOWN = "UNKNOWN"
_SPECIAL_DAY_TYPES = frozenset({"special_session", "muhurat_session", "shortened_session"})


@dataclass(frozen=True)
class DaySlotExpectation:
    """Expected intraday 5-minute slot specification for one instrument-kind and date."""

    trading_date: date
    calendar_coverage: str  # "VERIFIED" | "PARTIAL" | "UNKNOWN"
    day_type: str
    is_trading_day: bool
    schedule_id: str | None
    expected_slots: tuple[str, ...]
    ambiguous_cas_slots: tuple[str, ...]


@dataclass(frozen=True)
class DaySlotOutcome:
    """Evaluated slot counts and sample anomalies for one (instrument, date)."""

    trading_date: str
    calendar_coverage: str
    day_type: str
    expected: int
    observed: int
    ambiguous_obs: int
    duplicate_obs: int
    missing: int
    extra: int
    off_grid: int
    quarantined: int
    missing_sample: tuple[str, ...]
    extra_sample: tuple[str, ...]
    off_grid_sample: tuple[str, ...]


def _iter_dates(start: date, end: date) -> list[date]:
    days: list[date] = []
    cur = start
    while cur <= end:
        days.append(cur)
        cur += timedelta(days=1)
    return days


def _enum_hhmmss(start: time | None, end: time | None) -> tuple[str, ...]:
    if start is None or end is None:
        return ()
    slots: list[str] = []
    cur_min = start.hour * 60 + start.minute
    end_min = end.hour * 60 + end.minute
    while cur_min <= end_min:
        slots.append(f"{cur_min // 60:02d}:{cur_min % 60:02d}:00")
        cur_min += 5
    return tuple(slots)


def _is_on_5m_grid(hhmmss: str) -> bool:
    parts = hhmmss.split(":")
    if len(parts) != 3:
        return False
    try:
        hour, minute, sec_s = int(parts[0]), int(parts[1]), parts[2]
        if "." in sec_s:
            return False
        sec = int(sec_s)
    except ValueError:
        return False
    return 0 <= hour < 24 and 0 <= minute < 60 and sec == 0 and minute % 5 == 0


def _snapshot_covering(
    calendar: CompositeCalendarResolver, trading_date: date
) -> TradingCalendarSnapshot | None:
    for snap in calendar.active_snapshots:
        if snap.coverage_start <= trading_date <= snap.coverage_end:
            return snap
    return None


def classify_calendar_coverage(
    calendar: CompositeCalendarResolver, trading_date: date
) -> tuple[str, ResolvedCalendarDay]:
    """Classify calendar coverage strictly as VERIFIED, PARTIAL, or UNKNOWN."""
    cal_day = calendar.resolve_day(trading_date)
    if cal_day.reason == "No calendar snapshot covers this date.":
        return COVERAGE_UNKNOWN, cal_day
    if cal_day.day_type == "pending_session":
        return COVERAGE_UNKNOWN, cal_day
    if cal_day.reason.startswith("Fallback built-in session schedule"):
        return COVERAGE_UNKNOWN, cal_day
    if cal_day.is_trading_day and cal_day.schedule is None:
        return COVERAGE_UNKNOWN, cal_day
    if cal_day.is_verified:
        return COVERAGE_VERIFIED, cal_day
    return COVERAGE_PARTIAL, cal_day


def _ambiguous_cas_slots_from_snapshot(
    snap: TradingCalendarSnapshot | None,
    trading_date: date,
    core_slots: frozenset[str],
) -> tuple[str, ...]:
    if snap is None or trading_date < CAS_INITIAL_EFFECTIVE_DATE:
        return ()
    union: set[str] = set()
    rule = snap.day_rules.get(trading_date)
    if rule is not None:
        if rule.cas_continuous_start is not None and rule.cas_continuous_end is not None:
            union.update(_enum_hhmmss(rule.continuous_start, rule.continuous_end))
            union.update(_enum_hhmmss(rule.cas_continuous_start, rule.cas_continuous_end))
            union.update(_enum_hhmmss(rule.closing_auction_start, rule.closing_auction_end))
        return tuple(sorted(union - core_slots))
    for w in snap.schedule_windows:
        if w.effective_from <= trading_date and (
            w.effective_to is None or trading_date <= w.effective_to
        ):
            if w.cas_continuous_start is not None and w.cas_continuous_end is not None:
                union.update(_enum_hhmmss(w.continuous_start, w.continuous_end))
                union.update(_enum_hhmmss(w.cas_continuous_start, w.cas_continuous_end))
                union.update(_enum_hhmmss(w.closing_auction_start, w.closing_auction_end))
            break
    return tuple(sorted(union - core_slots))


def expected_slots_for_day(
    calendar: CompositeCalendarResolver,
    trading_date: date,
    *,
    instrument_kind: str,
) -> DaySlotExpectation:
    """Derive expected 5m bar-start slots without falling back silently to unverified weekdays."""
    coverage, cal_day = classify_calendar_coverage(calendar, trading_date)
    if coverage == COVERAGE_UNKNOWN or not cal_day.is_trading_day:
        return DaySlotExpectation(
            trading_date=trading_date,
            calendar_coverage=coverage,
            day_type=cal_day.day_type,
            is_trading_day=cal_day.is_trading_day,
            schedule_id=None,
            expected_slots=(),
            ambiguous_cas_slots=(),
        )

    snap = _snapshot_covering(calendar, trading_date)
    if instrument_kind == "INDEX":
        if cal_day.day_type in _SPECIAL_DAY_TYPES:
            core = tuple(sorted(dt.time().isoformat() for dt in cal_day.continuous_slots_ist))
            amb = (
                _ambiguous_cas_slots_from_snapshot(snap, trading_date, frozenset(core))
                if cal_day.eligibility_status == "NOT_ASSESSED"
                else ()
            )
            return DaySlotExpectation(
                trading_date=trading_date,
                calendar_coverage=coverage,
                day_type=cal_day.day_type,
                is_trading_day=True,
                schedule_id=cal_day.schedule.schedule_id if cal_day.schedule else None,
                expected_slots=core,
                ambiguous_cas_slots=amb,
            )
        idx_sched = resolve_index_session_schedule(trading_date)
        return DaySlotExpectation(
            trading_date=trading_date,
            calendar_coverage=coverage,
            day_type=cal_day.day_type,
            is_trading_day=True,
            schedule_id=idx_sched.schedule_id,
            expected_slots=_enum_hhmmss(idx_sched.continuous_start, idx_sched.continuous_end),
            ambiguous_cas_slots=_enum_hhmmss(
                idx_sched.ambiguous_window_start, idx_sched.ambiguous_window_end
            ),
        )

    core = tuple(sorted(dt.time().isoformat() for dt in cal_day.continuous_slots_ist))
    amb = (
        _ambiguous_cas_slots_from_snapshot(snap, trading_date, frozenset(core))
        if cal_day.eligibility_status == "NOT_ASSESSED"
        else ()
    )
    return DaySlotExpectation(
        trading_date=trading_date,
        calendar_coverage=coverage,
        day_type=cal_day.day_type,
        is_trading_day=True,
        schedule_id=cal_day.schedule.schedule_id if cal_day.schedule else None,
        expected_slots=core,
        ambiguous_cas_slots=amb,
    )


def evaluate_day_slots(
    expectation: DaySlotExpectation,
    observed_times: Sequence[str],
    quarantined_count: int,
) -> DaySlotOutcome:
    """Compare observed HH:MM:SS bar-starts against expected/ambiguous slots."""
    obs_set = set(observed_times)
    dup_count = len(observed_times) - len(obs_set)
    off_grid = sorted(t for t in obs_set if not _is_on_5m_grid(t))
    on_grid = obs_set - set(off_grid)
    exp_set = set(expectation.expected_slots)
    amb_set = set(expectation.ambiguous_cas_slots)

    missing = sorted(exp_set - on_grid) if expectation.calendar_coverage != COVERAGE_UNKNOWN else []
    amb_obs = sorted(on_grid & amb_set)
    if expectation.calendar_coverage == COVERAGE_UNKNOWN:
        extra: list[str] = []
    else:
        extra = sorted(on_grid - exp_set - amb_set)

    return DaySlotOutcome(
        trading_date=expectation.trading_date.isoformat(),
        calendar_coverage=expectation.calendar_coverage,
        day_type=expectation.day_type,
        expected=len(exp_set),
        observed=len(observed_times),
        ambiguous_obs=len(amb_obs),
        duplicate_obs=dup_count,
        missing=len(missing),
        extra=len(extra),
        off_grid=len(off_grid),
        quarantined=quarantined_count,
        missing_sample=tuple(missing[:10]),
        extra_sample=tuple(extra[:10]),
        off_grid_sample=tuple(off_grid[:10]),
    )


def _new_bucket() -> dict[str, int]:
    return {
        "dates": 0,
        "trading_dates": 0,
        "intraday_complete_dates": 0,
        "present_incomplete_dates": 0,
        "missing_entire_dates": 0,
        "expected_slots": 0,
        "observed_slots": 0,
        "ambiguous_cas_observed_slots": 0,
        "duplicate_slots": 0,
        "missing_slots": 0,
        "extra_slots": 0,
        "off_grid_slots": 0,
        "quarantined_slots": 0,
    }


def _accumulate(bucket: dict[str, int], outcome: DaySlotOutcome, *, is_trading: bool) -> None:
    bucket["dates"] += 1
    if is_trading:
        bucket["trading_dates"] += 1
        if outcome.observed == 0 and outcome.expected > 0:
            bucket["missing_entire_dates"] += 1
        elif outcome.missing == 0 and outcome.extra == 0 and outcome.off_grid == 0:
            if outcome.quarantined == 0:
                bucket["intraday_complete_dates"] += 1
            else:
                bucket["present_incomplete_dates"] += 1
        else:
            bucket["present_incomplete_dates"] += 1
    bucket["expected_slots"] += outcome.expected
    bucket["observed_slots"] += outcome.observed
    bucket["ambiguous_cas_observed_slots"] += outcome.ambiguous_obs
    bucket["duplicate_slots"] += outcome.duplicate_obs
    bucket["missing_slots"] += outcome.missing
    bucket["extra_slots"] += outcome.extra
    bucket["off_grid_slots"] += outcome.off_grid
    bucket["quarantined_slots"] += outcome.quarantined


def run_audit(
    *,
    canonical_db: Path,
    backfill_state_db: Path,
    from_date: date,
    to_date: date,
    registry_path: Path = DEFAULT_REGISTRY,
    calendar_paths: Sequence[Path] = DEFAULT_CALENDARS,
    per_date_csv: Path | None = None,
) -> dict[str, object]:
    """Run full read-only intraday 5-minute completeness audit."""
    registry = load_nifty50_registry(registry_path)
    calendar = CompositeCalendarResolver(tuple(load_calendar_snapshot(p) for p in calendar_paths))
    all_days = _iter_dates(from_date, to_date)

    eq_exp_by_day = {
        d.isoformat(): expected_slots_for_day(calendar, d, instrument_kind="EQUITY")
        for d in all_days
    }
    idx_exp_by_day = {
        d.isoformat(): expected_slots_for_day(calendar, d, instrument_kind="INDEX")
        for d in all_days
    }
    calendar_day_coverage_counts = {
        COVERAGE_VERIFIED: sum(
            1 for e in eq_exp_by_day.values() if e.calendar_coverage == COVERAGE_VERIFIED
        ),
        COVERAGE_PARTIAL: sum(
            1 for e in eq_exp_by_day.values() if e.calendar_coverage == COVERAGE_PARTIAL
        ),
        COVERAGE_UNKNOWN: sum(
            1 for e in eq_exp_by_day.values() if e.calendar_coverage == COVERAGE_UNKNOWN
        ),
    }

    conn = sqlite3.connect(f"file:{quote(str(canonical_db.resolve()))}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    sconn = sqlite3.connect(f"file:{quote(str(backfill_state_db.resolve()))}?mode=ro", uri=True)
    sconn.row_factory = sqlite3.Row

    # Single streaming SQL pass over canonical candles.
    obs_map: dict[tuple[str, str, str], list[str]] = {}
    first_last: dict[tuple[str, str], tuple[str, str]] = {}
    total_bars_by_key: dict[tuple[str, str], int] = {}
    for row in conn.execute(
        """
        SELECT instrument_kind, instrument_key, exchange_local_date,
               GROUP_CONCAT(exchange_local_time, ',') AS times_csv,
               COUNT(*) AS cnt,
               MIN(bar_start_utc) AS min_utc,
               MAX(bar_start_utc) AS max_utc
        FROM canonical_candles_v2
        WHERE exchange_local_date BETWEEN ? AND ?
        GROUP BY instrument_kind, instrument_key, exchange_local_date
        """,
        (from_date.isoformat(), to_date.isoformat()),
    ):
        kind = str(row["instrument_kind"])
        ikey = str(row["instrument_key"])
        day_s = str(row["exchange_local_date"])
        obs_map[(kind, ikey, day_s)] = str(row["times_csv"]).split(",") if row["times_csv"] else []
        total_bars_by_key[(kind, ikey)] = total_bars_by_key.get((kind, ikey), 0) + int(row["cnt"])
        prev = first_last.get((kind, ikey))
        mn_u, mx_u = str(row["min_utc"]), str(row["max_utc"])
        first_last[(kind, ikey)] = (
            mn_u if prev is None or mn_u < prev[0] else prev[0],
            mx_u if prev is None or mx_u > prev[1] else prev[1],
        )

    # Single streaming pass over quarantine records.
    quar_map: dict[tuple[str, str, str], int] = {}
    quarantine_null_date = 0
    quarantine_provenance: list[dict[str, object]] = []
    for qr in conn.execute("SELECT * FROM quarantine_records_v2 ORDER BY id"):
        q_kind = str(qr["instrument_kind"] or "")
        q_key = str(qr["instrument_key"] or "")
        q_day = str(qr["exchange_local_date"]) if qr["exchange_local_date"] is not None else None
        if q_day is None:
            quarantine_null_date += 1
        elif from_date.isoformat() <= q_day <= to_date.isoformat():
            quar_map[(q_kind, q_key, q_day)] = quar_map.get((q_kind, q_key, q_day), 0) + 1
        quarantine_provenance.append(
            {
                "id": int(qr["id"]),
                "trading_symbol": qr["trading_symbol"],
                "instrument_key": qr["instrument_key"],
                "original_source_timestamp": qr["original_source_timestamp"],
                "source_raw_sha256": qr["source_raw_sha256"],
                "source_record_index": int(qr["source_record_index"]),
                "source_raw_file_path": qr["source_raw_file_path"],
                "source_manifest_file_path": qr["source_manifest_file_path"],
                "reason_codes": json.loads(str(qr["reason_codes_json"])),
            }
        )

    idx_key = registry.index_definition.instrument_key
    idx_non_null_vol = int(
        conn.execute(
            "SELECT COUNT(*) FROM canonical_candles_v2 "
            "WHERE instrument_kind='INDEX' AND instrument_key=? AND volume IS NOT NULL "
            "AND exchange_local_date BETWEEN ? AND ?",
            (idx_key, from_date.isoformat(), to_date.isoformat()),
        ).fetchone()[0]
    )
    chunk_status_counts = {
        str(r[0]): int(r[1])
        for r in sconn.execute("SELECT status, COUNT(*) FROM backfill_chunks GROUP BY status")
    }
    schema_meta = {str(r[0]): str(r[1]) for r in conn.execute("SELECT key, value FROM schema_meta")}
    conn.close()
    sconn.close()

    csv_rows: list[list[object]] = []

    def _audit_series(
        *,
        kind: str,
        symbol: str,
        ikey: str,
        span_start: date,
        span_end: date,
        exp_lookup: dict[str, DaySlotExpectation],
        availability: str,
        extra_meta: dict[str, object] | None = None,
    ) -> tuple[dict[str, object], dict[str, dict[str, int]], list[dict[str, object]]]:
        s_iso, e_iso = span_start.isoformat(), span_end.isoformat()
        by_cov = {
            COVERAGE_VERIFIED: _new_bucket(),
            COVERAGE_PARTIAL: _new_bucket(),
            COVERAGE_UNKNOWN: _new_bucket(),
        }
        overall = _new_bucket()
        anomalies: list[dict[str, object]] = []
        observed_on_unknown = 0
        min_utc: str | None = None
        max_utc: str | None = None
        obs_trading_days = 0
        exp_trading_days = 0

        for d in _iter_dates(span_start, span_end):
            d_iso = d.isoformat()
            exp = exp_lookup[d_iso]
            obs_times = obs_map.get((kind, ikey, d_iso), [])
            q_cnt = quar_map.get((kind, ikey, d_iso), 0)
            if not exp.is_trading_day and not obs_times and q_cnt == 0:
                continue
            outcome = evaluate_day_slots(exp, obs_times, q_cnt)
            if exp.is_trading_day and exp.calendar_coverage != COVERAGE_UNKNOWN:
                exp_trading_days += 1
            if obs_times:
                obs_trading_days += 1
            if exp.calendar_coverage == COVERAGE_UNKNOWN and obs_times:
                observed_on_unknown += len(obs_times)
            _accumulate(by_cov[exp.calendar_coverage], outcome, is_trading=exp.is_trading_day)
            _accumulate(overall, outcome, is_trading=exp.is_trading_day)
            if per_date_csv is not None:
                csv_rows.append(
                    [
                        kind,
                        symbol,
                        ikey,
                        d_iso,
                        exp.calendar_coverage,
                        exp.day_type,
                        outcome.expected,
                        outcome.observed,
                        outcome.ambiguous_obs,
                        outcome.duplicate_obs,
                        outcome.missing,
                        outcome.extra,
                        outcome.off_grid,
                        outcome.quarantined,
                    ]
                )
            if (
                outcome.missing > 0
                or outcome.extra > 0
                or outcome.off_grid > 0
                or outcome.quarantined > 0
                or outcome.duplicate_obs > 0
                or (exp.calendar_coverage == COVERAGE_UNKNOWN and outcome.observed > 0)
            ):
                anomalies.append(
                    {
                        "instrument_kind": kind,
                        "trading_symbol": symbol,
                        "instrument_key": ikey,
                        "date": d_iso,
                        "calendar_coverage": exp.calendar_coverage,
                        "day_type": exp.day_type,
                        "expected": outcome.expected,
                        "observed": outcome.observed,
                        "ambiguous_cas_obs": outcome.ambiguous_obs,
                        "missing": outcome.missing,
                        "extra": outcome.extra,
                        "off_grid": outcome.off_grid,
                        "quarantined": outcome.quarantined,
                        "missing_sample": list(outcome.missing_sample),
                        "extra_sample": list(outcome.extra_sample),
                        "off_grid_sample": list(outcome.off_grid_sample),
                    }
                )

        # Preserve bounds across full series where available inside span.
        if obs_trading_days > 0:
            fl = first_last.get((kind, ikey))
            if fl is not None and s_iso == from_date.isoformat() and e_iso == to_date.isoformat():
                min_utc, max_utc = fl

        summary: dict[str, object] = {
            "trading_symbol": symbol,
            "instrument_key": ikey if availability == "AVAILABLE_IN_BOD" else None,
            "availability": availability,
            "span_start": s_iso,
            "span_end": e_iso,
            "expected_trading_days": exp_trading_days,
            "observed_trading_days": obs_trading_days,
            "intraday_complete_dates": overall["intraday_complete_dates"],
            "present_but_incomplete_dates": overall["present_incomplete_dates"],
            "missing_entire_dates": overall["missing_entire_dates"],
            "expected_slots": overall["expected_slots"],
            "observed_slots": overall["observed_slots"],
            "ambiguous_cas_observed_slots": overall["ambiguous_cas_observed_slots"],
            "duplicate_slots": overall["duplicate_slots"],
            "missing_slots": overall["missing_slots"],
            "extra_slots": overall["extra_slots"],
            "off_grid_slots": overall["off_grid_slots"],
            "quarantined_slots": overall["quarantined_slots"],
            "observed_on_unknown_dates": observed_on_unknown,
            "by_calendar_coverage": by_cov,
            "anomaly_dates_count": len(anomalies),
            "first_utc_series": min_utc,
            "last_utc_series": max_utc,
        }
        if extra_meta:
            summary.update(extra_meta)
        return summary, by_cov, anomalies

    # (a) NIFTY 50 Index
    idx_summary, idx_cov, idx_anomalies = _audit_series(
        kind="INDEX",
        symbol=registry.index_definition.trading_symbol,
        ikey=idx_key,
        span_start=from_date,
        span_end=to_date,
        exp_lookup=idx_exp_by_day,
        availability="AVAILABLE_IN_BOD",
        extra_meta={"non_null_volume_rows": idx_non_null_vol},
    )

    # (b) Equity membership periods
    equity_reports: list[dict[str, object]] = []
    eq_anomalies: list[dict[str, object]] = []
    eq_cov_totals = {
        COVERAGE_VERIFIED: _new_bucket(),
        COVERAGE_PARTIAL: _new_bucket(),
        COVERAGE_UNKNOWN: _new_bucket(),
    }
    in_index_bars_by_key: dict[str, int] = {}
    for p, ov_s, ov_e in registry.membership_intervals_for_range(from_date, to_date):
        if p.provider_availability != "AVAILABLE_IN_BOD" or p.instrument_key is None:
            unavail_summary, unavail_cov, _ = _audit_series(
                kind="EQUITY",
                symbol=p.trading_symbol,
                ikey=p.security_id,
                span_start=ov_s,
                span_end=ov_e,
                exp_lookup=eq_exp_by_day,
                availability=p.provider_availability,
                extra_meta={"security_id": p.security_id, "is_temporary_spinoff": False},
            )
            equity_reports.append(unavail_summary)
            for cov_k, bucket in unavail_cov.items():
                for fk, fv in bucket.items():
                    eq_cov_totals[cov_k][fk] += fv
            continue

        eff_start = max(ov_s, p.trading_listed_from) if p.trading_listed_from is not None else ov_s
        eq_s, eq_c, eq_a = _audit_series(
            kind="EQUITY",
            symbol=p.trading_symbol,
            ikey=p.instrument_key,
            span_start=eff_start,
            span_end=ov_e,
            exp_lookup=eq_exp_by_day,
            availability=p.provider_availability,
            extra_meta={
                "security_id": p.security_id,
                "membership_start": ov_s.isoformat(),
                "membership_end": ov_e.isoformat(),
                "listed_from_for_expectation": eff_start.isoformat(),
                "is_temporary_spinoff": p.is_temporary_spinoff,
            },
        )
        equity_reports.append(eq_s)
        eq_anomalies.extend(eq_a)
        in_index_bars_by_key[p.instrument_key] = in_index_bars_by_key.get(
            p.instrument_key, 0
        ) + int(str(eq_s["observed_slots"]))
        for cov_k, bucket in eq_c.items():
            for fk, fv in bucket.items():
                eq_cov_totals[cov_k][fk] += fv

    # (c) Out-of-index warm-up bars
    out_of_index: list[dict[str, object]] = []
    for (kind, ikey), total_b in sorted(total_bars_by_key.items()):
        if kind != "EQUITY":
            continue
        in_b = in_index_bars_by_key.get(ikey, 0)
        if total_b > in_b:
            out_of_index.append(
                {
                    "instrument_key": ikey,
                    "total_bars": total_b,
                    "in_index_bars": in_b,
                    "out_of_index_warmup_bars": total_b - in_b,
                }
            )

    if per_date_csv is not None:
        per_date_csv.parent.mkdir(parents=True, exist_ok=True)
        with per_date_csv.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(
                [
                    "instrument_kind",
                    "trading_symbol",
                    "instrument_key",
                    "date",
                    "calendar_coverage",
                    "day_type",
                    "expected_slots",
                    "observed_slots",
                    "ambiguous_cas_observed_slots",
                    "duplicate_slots",
                    "missing_slots",
                    "extra_slots",
                    "off_grid_slots",
                    "quarantined_slots",
                ]
            )
            writer.writerows(csv_rows)

    verified_dates, partial_dates = registry.verified_date_summary()
    all_missing_slots = int(str(idx_summary["missing_slots"])) + sum(
        int(str(r["missing_slots"])) for r in equity_reports
    )
    available_missing_slots = int(str(idx_summary["missing_slots"])) + sum(
        int(str(r["missing_slots"]))
        for r in equity_reports
        if r["availability"] == "AVAILABLE_IN_BOD"
    )
    all_extra_slots = int(str(idx_summary["extra_slots"])) + sum(
        int(str(r["extra_slots"])) for r in equity_reports
    )
    all_off_grid_slots = int(str(idx_summary["off_grid_slots"])) + sum(
        int(str(r["off_grid_slots"])) for r in equity_reports
    )
    all_quarantined_slots = int(str(idx_summary["quarantined_slots"])) + sum(
        int(str(r["quarantined_slots"])) for r in equity_reports
    )
    all_ambiguous_cas_obs = int(str(idx_summary["ambiguous_cas_observed_slots"])) + sum(
        int(str(r["ambiguous_cas_observed_slots"])) for r in equity_reports
    )

    if (
        available_missing_slots == 0
        and all_extra_slots == 0
        and all_off_grid_slots == 0
        and all_quarantined_slots == 0
        and all_missing_slots == 0
        and calendar_day_coverage_counts[COVERAGE_PARTIAL] == 0
        and calendar_day_coverage_counts[COVERAGE_UNKNOWN] == 0
    ):
        intraday_verdict = "PASS"
    else:
        intraday_verdict = "PARTIAL"

    return {
        "audit_schema_version": "2.0",
        "canonical_db": str(canonical_db),
        "schema_meta": schema_meta,
        "range": {"from_date": from_date.isoformat(), "to_date": to_date.isoformat()},
        "registry_version": registry.registry_version,
        "registry_sha256": registry.registry_sha256,
        "calendar_version": calendar.calendar_version,
        "calendar_day_coverage_counts": calendar_day_coverage_counts,
        "registry_date_status": {
            "verified_dates": verified_dates,
            "partial_dates": partial_dates,
        },
        "backfill_chunk_counts": chunk_status_counts,
        "intraday_completeness_verdict": intraday_verdict,
        "totals": {
            "missing_slots_incl_unavailable_hdfc": all_missing_slots,
            "missing_slots_available_instruments": available_missing_slots,
            "extra_slots": all_extra_slots,
            "off_grid_slots": all_off_grid_slots,
            "quarantined_slots": all_quarantined_slots,
            "ambiguous_cas_observed_slots": all_ambiguous_cas_obs,
            "quarantine_records_null_date": quarantine_null_date,
        },
        "index_series": idx_summary,
        "index_by_calendar_coverage": idx_cov,
        "equity_by_calendar_coverage": eq_cov_totals,
        "equity_membership_periods": equity_reports,
        "out_of_index_warmup_spans": out_of_index,
        "index_anomalies_count": len(idx_anomalies),
        "index_anomalies": idx_anomalies[:100],
        "equity_anomalies_count": len(eq_anomalies),
        "equity_anomalies_sample": eq_anomalies[:100],
        "quarantine_provenance": quarantine_provenance,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Intraday 5m audit for NIFTY 50 v2 canonical DB.")
    parser.add_argument("--canonical-db", type=Path, required=True)
    parser.add_argument("--backfill-state-db", type=Path, required=True)
    parser.add_argument("--from-date", type=date.fromisoformat, default=date(2022, 1, 1))
    parser.add_argument("--to-date", type=date.fromisoformat, default=date(2027, 1, 1))
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--per-date-csv", type=Path, default=None)
    args = parser.parse_args(argv)

    report = run_audit(
        canonical_db=args.canonical_db,
        backfill_state_db=args.backfill_state_db,
        from_date=args.from_date,
        to_date=args.to_date,
        per_date_csv=args.per_date_csv,
    )
    text = json.dumps(report, indent=2) + "\n"
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    compact = {
        k: report[k]
        for k in (
            "audit_schema_version",
            "intraday_completeness_verdict",
            "calendar_day_coverage_counts",
            "totals",
            "index_anomalies_count",
            "equity_anomalies_count",
        )
    }
    print(json.dumps(compact, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
