#!/usr/bin/env python3
"""Read-only completeness & point-in-time audit for nifty50_canonical_v1.sqlite3.

Reports coverage separately for:
(a) NSE_INDEX|Nifty 50
(b) Equity constituents strictly over their evidenced membership intervals
(c) Warm-up / out-of-index bars stored separately from in-index dates
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections.abc import Sequence
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import quote

from fuzzy_journey.data.universes import load_nifty50_registry
from fuzzy_journey.data.validation.calendar import (
    CompositeCalendarResolver,
    load_calendar_snapshot,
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


def _iter_dates(start: date, end: date) -> list[date]:
    days: list[date] = []
    cur = start
    while cur <= end:
        days.append(cur)
        cur += timedelta(days=1)
    return days


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit NIFTY 50 v2 canonical DB read-only.")
    parser.add_argument("--canonical-db", type=Path, required=True)
    parser.add_argument("--backfill-state-db", type=Path, required=True)
    parser.add_argument("--from-date", type=date.fromisoformat, default=date(2022, 1, 1))
    parser.add_argument("--to-date", type=date.fromisoformat, default=date(2027, 1, 1))
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args(argv)

    registry = load_nifty50_registry(DEFAULT_REGISTRY)
    calendar = CompositeCalendarResolver(
        tuple(load_calendar_snapshot(p) for p in DEFAULT_CALENDARS)
    )
    all_days = _iter_dates(args.from_date, args.to_date)
    expected_trading_days = {
        d.isoformat() for d in all_days if calendar.resolve_day(d).is_trading_day
    }

    conn = sqlite3.connect(f"file:{quote(str(args.canonical_db.resolve()))}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    sconn = sqlite3.connect(
        f"file:{quote(str(args.backfill_state_db.resolve()))}?mode=ro", uri=True
    )
    sconn.row_factory = sqlite3.Row

    # (a) NIFTY 50 Index
    idx_key = registry.index_definition.instrument_key
    idx_row = conn.execute(
        """
        SELECT COUNT(*) AS bars, COUNT(DISTINCT exchange_local_date) AS days,
               MIN(bar_start_utc) AS first_utc, MAX(bar_start_utc) AS last_utc,
               SUM(CASE WHEN volume IS NOT NULL THEN 1 ELSE 0 END) AS nonzero_vol_rows
        FROM canonical_candles_v2
        WHERE instrument_kind='INDEX' AND instrument_key=?
          AND exchange_local_date BETWEEN ? AND ?
        """,
        (idx_key, args.from_date.isoformat(), args.to_date.isoformat()),
    ).fetchone()
    idx_obs_days = {
        str(r[0])
        for r in conn.execute(
            "SELECT DISTINCT exchange_local_date FROM canonical_candles_v2 "
            "WHERE instrument_kind='INDEX' AND instrument_key=? "
            "AND exchange_local_date BETWEEN ? AND ?",
            (idx_key, args.from_date.isoformat(), args.to_date.isoformat()),
        )
    }
    idx_quar = int(
        conn.execute(
            "SELECT COUNT(*) FROM quarantine_records_v2 WHERE instrument_kind='INDEX'"
        ).fetchone()[0]
    )

    # Chunk journal summary
    chunk_status_counts = {
        str(r[0]): int(r[1])
        for r in sconn.execute("SELECT status, COUNT(*) FROM backfill_chunks GROUP BY status")
    }

    # (b) & (c) Equity membership-period vs out-of-index warm-up bars
    equity_reports: list[dict[str, object]] = []
    seen_keys: dict[str, list[tuple[date, date]]] = {}
    for p, ov_s, ov_e in registry.membership_intervals_for_range(args.from_date, args.to_date):
        key_id = p.instrument_key or p.security_id
        if p.provider_availability != "AVAILABLE_IN_BOD" or p.instrument_key is None:
            exp_days = sorted(
                d for d in expected_trading_days if ov_s.isoformat() <= d <= ov_e.isoformat()
            )
            equity_reports.append(
                {
                    "trading_symbol": p.trading_symbol,
                    "security_id": p.security_id,
                    "instrument_key": None,
                    "membership_start": ov_s.isoformat(),
                    "membership_end": ov_e.isoformat(),
                    "availability": p.provider_availability,
                    "expected_trading_days": len(exp_days),
                    "observed_trading_days": 0,
                    "in_index_bars": 0,
                    "quarantined": 0,
                    "first_utc": None,
                    "last_utc": None,
                    "missing_dates_count": len(exp_days),
                }
            )
            continue

        seen_keys.setdefault(p.instrument_key, []).append((ov_s, ov_e))
        eff_start = max(ov_s, p.trading_listed_from) if p.trading_listed_from is not None else ov_s
        r = conn.execute(
            """
            SELECT COUNT(*) AS bars, COUNT(DISTINCT exchange_local_date) AS days,
                   MIN(bar_start_utc) AS first_utc, MAX(bar_start_utc) AS last_utc
            FROM canonical_candles_v2
            WHERE instrument_kind='EQUITY' AND instrument_key=?
              AND exchange_local_date BETWEEN ? AND ?
            """,
            (key_id, ov_s.isoformat(), ov_e.isoformat()),
        ).fetchone()
        obs_days = {
            str(x[0])
            for x in conn.execute(
                "SELECT DISTINCT exchange_local_date FROM canonical_candles_v2 "
                "WHERE instrument_kind='EQUITY' AND instrument_key=? "
                "AND exchange_local_date BETWEEN ? AND ?",
                (key_id, ov_s.isoformat(), ov_e.isoformat()),
            )
        }
        quar = int(
            conn.execute(
                "SELECT COUNT(*) FROM quarantine_records_v2 "
                "WHERE instrument_kind='EQUITY' AND instrument_key=? "
                "AND exchange_local_date BETWEEN ? AND ?",
                (key_id, ov_s.isoformat(), ov_e.isoformat()),
            ).fetchone()[0]
        )
        exp_listed_days = sorted(
            d for d in expected_trading_days if eff_start.isoformat() <= d <= ov_e.isoformat()
        )
        missing_listed = [d for d in exp_listed_days if d not in obs_days]
        equity_reports.append(
            {
                "trading_symbol": p.trading_symbol,
                "security_id": p.security_id,
                "instrument_key": p.instrument_key,
                "membership_start": ov_s.isoformat(),
                "membership_end": ov_e.isoformat(),
                "listed_from_for_expectation": eff_start.isoformat(),
                "is_temporary_spinoff": p.is_temporary_spinoff,
                "availability": p.provider_availability,
                "expected_trading_days": len(exp_listed_days),
                "observed_trading_days": int(r["days"]),
                "in_index_bars": int(r["bars"]),
                "quarantined": quar,
                "first_utc": r["first_utc"],
                "last_utc": r["last_utc"],
                "missing_dates_count": len(missing_listed),
                "missing_dates_sample": missing_listed[:10],
            }
        )

    # (c) Out-of-index warm-up spans (e.g. starter 10 stocks outside membership dates)
    out_of_index: list[dict[str, object]] = []
    for inst_key, spans in sorted(seen_keys.items()):
        total_eq_bars = int(
            conn.execute(
                "SELECT COUNT(*) FROM canonical_candles_v2 "
                "WHERE instrument_kind='EQUITY' AND instrument_key=?",
                (inst_key,),
            ).fetchone()[0]
        )
        in_idx_clauses = " OR ".join("exchange_local_date BETWEEN ? AND ?" for _ in spans)
        params: list[object] = [inst_key]
        for s, e in spans:
            params.extend([s.isoformat(), e.isoformat()])
        in_idx_bars = int(
            conn.execute(
                f"SELECT COUNT(*) FROM canonical_candles_v2 "  # noqa: S608 - static clause
                f"WHERE instrument_kind='EQUITY' AND instrument_key=? AND ({in_idx_clauses})",
                params,
            ).fetchone()[0]
        )
        if total_eq_bars > in_idx_bars:
            out_of_index.append(
                {
                    "instrument_key": inst_key,
                    "total_bars": total_eq_bars,
                    "in_index_bars": in_idx_bars,
                    "out_of_index_warmup_bars": total_eq_bars - in_idx_bars,
                }
            )

    conn.close()
    sconn.close()

    verified_dates, partial_dates = registry.verified_date_summary()
    report = {
        "range": {"from_date": args.from_date.isoformat(), "to_date": args.to_date.isoformat()},
        "registry_version": registry.registry_version,
        "registry_sha256": registry.registry_sha256,
        "calendar_version": calendar.calendar_version,
        "registry_date_status": {"verified_dates": verified_dates, "partial_dates": partial_dates},
        "backfill_chunk_counts": chunk_status_counts,
        "index_series": {
            "instrument_key": idx_key,
            "expected_trading_days": len(expected_trading_days),
            "observed_trading_days": int(idx_row["days"]),
            "bars": int(idx_row["bars"]),
            "non_null_volume_rows": int(idx_row["nonzero_vol_rows"]),
            "quarantined": idx_quar,
            "first_utc": idx_row["first_utc"],
            "last_utc": idx_row["last_utc"],
            "missing_dates": sorted(expected_trading_days - idx_obs_days),
        },
        "equity_membership_periods": equity_reports,
        "out_of_index_warmup_spans": out_of_index,
    }
    text = json.dumps(report, indent=2) + "\n"
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
