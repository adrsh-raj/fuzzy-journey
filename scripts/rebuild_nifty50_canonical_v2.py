#!/usr/bin/env python3
"""Reproducible immutable migration: nifty50_canonical_v1 -> nifty50_canonical_v2.

Guarantees:
- Never modifies ``--source-db`` (v1) or any raw/manifest artifact; verifies
  source DB SHA-256 before AND after migration.
- Refuses to overwrite an existing ``--target-db`` (fail-closed).
- Re-normalizes the archived ``2024-03`` and ``2024-05`` ``NSE_INDEX|Nifty 50``
  raw artifacts against the corrected ``CompositeCalendarResolver`` and
  verifies that ONLY the 24 DR split Session-2 bars (``11:30..12:25 IST`` on
  ``2024-03-02`` and ``2024-05-18``) change from ``unclassified_extended`` to
  ``continuous``.
- Resolves and cryptographically verifies raw SHA-256, manifest JSON, detached
  ``.sha256`` sidecar, ``instrument_key``, ``source_record_index``, exact raw
  row payload, and timestamp for every quarantine record lacking provenance
  paths, and populates ONLY ``source_raw_file_path`` and
  ``source_manifest_file_path`` in v2.
- Emits deterministic JSON reports for the migration and quarantine linkage.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import quote

from fuzzy_journey.data.canonical.nifty50_normalizer import normalize_raw_v2
from fuzzy_journey.data.validation.calendar import (
    CompositeCalendarResolver,
    load_calendar_snapshot,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CALENDARS: tuple[Path, ...] = (
    REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2022_v1_partial.json",
    REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2023_v2_partial.json",
    REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2024_v2_partial.json",
    REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2025_v1_partial.json",
    REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2026_v2.json",
    REPO_ROOT / "configs" / "calendars" / "nse_eq_calendar_2027_v1_partial.json",
)
DR_INDEX_CHUNKS: tuple[tuple[date, date], ...] = (
    (date(2024, 3, 1), date(2024, 3, 31)),
    (date(2024, 5, 1), date(2024, 5, 31)),
)
EXPECTED_DR_DATES = frozenset({"2024-03-02", "2024-05-18"})


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _verify_manifest_and_raw(
    data_dir: Path,
    raw_rel: str,
    man_rel: str,
    expected_raw_sha: str,
    expected_key: str,
) -> tuple[bytes, dict[str, object]]:
    raw_p = data_dir / raw_rel
    man_p = data_dir / man_rel
    side_p = man_p.with_suffix(man_p.suffix + ".sha256")
    if not (raw_p.is_file() and man_p.is_file() and side_p.is_file()):
        raise RuntimeError(f"Missing raw/manifest/sidecar for {raw_rel}")
    raw_bytes = raw_p.read_bytes()
    actual_raw_sha = hashlib.sha256(raw_bytes).hexdigest()
    if actual_raw_sha != expected_raw_sha.lower():
        raise RuntimeError(
            f"Raw SHA-256 mismatch for {raw_rel}: {actual_raw_sha} != {expected_raw_sha}"
        )
    man_bytes = man_p.read_bytes()
    actual_man_sha = hashlib.sha256(man_bytes).hexdigest()
    expected_man_sha = side_p.read_text(encoding="ascii").strip().lower()
    if actual_man_sha != expected_man_sha:
        raise RuntimeError(f"Manifest sidecar SHA-256 mismatch for {man_rel}")
    man_json = json.loads(man_bytes.decode("utf-8"))
    if not isinstance(man_json, dict):
        raise RuntimeError(f"Manifest root is not an object: {man_rel}")
    if str(man_json.get("sha256", "")).lower() != actual_raw_sha:
        raise RuntimeError(f"Manifest sha256 disagrees with raw bytes: {man_rel}")
    if man_json.get("raw_file_path") != raw_rel:
        raise RuntimeError(f"Manifest raw_file_path mismatch: {man_rel}")
    if man_json.get("instrument_key") != expected_key:
        raise RuntimeError(f"Manifest instrument_key mismatch: {man_rel}")
    return raw_bytes, man_json


def _count_snapshot(conn: sqlite3.Connection) -> dict[str, int]:
    def _s(sql: str) -> int:
        row = conn.execute(sql).fetchone()
        return int(row[0]) if row else 0

    return {
        "equity_candles": _s(
            "SELECT COUNT(*) FROM canonical_candles_v2 WHERE instrument_kind='EQUITY'"
        ),
        "index_candles": _s(
            "SELECT COUNT(*) FROM canonical_candles_v2 WHERE instrument_kind='INDEX'"
        ),
        "observations": _s("SELECT COUNT(*) FROM canonical_observations_v2"),
        "revisions": _s("SELECT COUNT(*) FROM observation_revisions_v2"),
        "quarantine": _s("SELECT COUNT(*) FROM quarantine_records_v2"),
        "quarantine_missing_provenance": _s(
            "SELECT COUNT(*) FROM quarantine_records_v2 "
            "WHERE source_raw_file_path IS NULL OR source_manifest_file_path IS NULL"
        ),
        "index_continuous": _s(
            "SELECT COUNT(*) FROM canonical_candles_v2 "
            "WHERE instrument_kind='INDEX' AND session_class='continuous'"
        ),
        "index_unclassified_extended": _s(
            "SELECT COUNT(*) FROM canonical_candles_v2 "
            "WHERE instrument_kind='INDEX' AND session_class='unclassified_extended'"
        ),
        "ingestion_runs": _s("SELECT COUNT(*) FROM ingestion_runs_v2"),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Migrate NIFTY 50 canonical DB v1 -> v2.")
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--source-db", type=Path, required=True)
    parser.add_argument("--target-db", type=Path, required=True)
    parser.add_argument("--backfill-state-db", type=Path, required=True)
    parser.add_argument("--migration-report", type=Path, required=True)
    parser.add_argument("--quarantine-report", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    source_db = args.source_db.resolve()
    target_db = args.target_db.resolve()
    state_db = args.backfill_state_db.resolve()
    data_dir = args.data_dir.resolve()

    if not source_db.is_file():
        print(f"Error: source DB not found: {source_db}", file=sys.stderr)
        return 2
    if not args.dry_run and target_db.exists():
        print(f"Error: target DB already exists (refusing overwrite): {target_db}", file=sys.stderr)
        return 2

    calendar = CompositeCalendarResolver(
        tuple(load_calendar_snapshot(p) for p in DEFAULT_CALENDARS)
    )
    now_iso = datetime.now(UTC).isoformat()

    src_conn = sqlite3.connect(f"file:{quote(str(source_db))}?mode=ro", uri=True)
    src_conn.row_factory = sqlite3.Row
    sconn = sqlite3.connect(f"file:{quote(str(state_db))}?mode=ro", uri=True)
    sconn.row_factory = sqlite3.Row

    # 1. Verify DR split-session changes read-only against archived raw/manifest/sidecars.
    dr_updates: list[tuple[int, str, str, str, str]] = []
    dr_chunk_evidence: list[dict[str, object]] = []
    for from_d, to_d in DR_INDEX_CHUNKS:
        b_row = sconn.execute(
            """
            SELECT last_raw_sha256, last_raw_file_path, last_manifest_file_path
            FROM backfill_chunks
            WHERE provider='upstox' AND instrument_key='NSE_INDEX|Nifty 50'
              AND interval='5m' AND from_date=? AND to_date=?
            """,
            (from_d.isoformat(), to_d.isoformat()),
        ).fetchone()
        if b_row is None:
            raise RuntimeError(f"Missing backfill chunk for index {from_d}..{to_d}")
        raw_sha = str(b_row["last_raw_sha256"])
        raw_rel = str(b_row["last_raw_file_path"])
        man_rel = str(b_row["last_manifest_file_path"])
        raw_bytes, _ = _verify_manifest_and_raw(
            data_dir, raw_rel, man_rel, raw_sha, "NSE_INDEX|Nifty 50"
        )
        norm = normalize_raw_v2(
            raw_bytes,
            instrument_kind="INDEX",
            instrument_key="NSE_INDEX|Nifty 50",
            trading_symbol="NIFTY",
            provider="upstox",
            interval="5m",
            from_date=from_d,
            to_date=to_d,
            ingested_at_utc=now_iso,
            calendar=calendar,
            expected_raw_sha256=raw_sha,
        )
        if norm.quarantine:
            raise RuntimeError(f"Unexpected quarantine in index {from_d}..{to_d}")
        reclass_in_chunk = 0
        for candle in norm.accepted:
            ex = src_conn.execute(
                """
                SELECT id, session_class, open, high, low, close, volume,
                       open_interest, session_schedule_id, volume_availability, oi_availability
                FROM canonical_candles_v2
                WHERE provider='upstox' AND instrument_kind='INDEX'
                  AND instrument_key='NSE_INDEX|Nifty 50' AND interval='5m'
                  AND bar_start_utc=?
                """,
                (candle.bar_start_utc,),
            ).fetchone()
            if ex is None:
                raise RuntimeError(f"Missing canonical row for {candle.bar_start_utc}")
            if (
                float(ex["open"]) != candle.open
                or float(ex["high"]) != candle.high
                or float(ex["low"]) != candle.low
                or float(ex["close"]) != candle.close
                or ex["volume"] != candle.volume
                or ex["open_interest"] != candle.open_interest
                or str(ex["session_schedule_id"]) != candle.session_schedule_id
                or str(ex["volume_availability"]) != candle.volume_availability
                or str(ex["oi_availability"]) != candle.oi_availability
            ):
                raise RuntimeError(f"Unexpected non-session_class diff on {candle.bar_start_utc}")
            if str(ex["session_class"]) != candle.session_class:
                if candle.exchange_local_date not in EXPECTED_DR_DATES:
                    raise RuntimeError(
                        f"Unexpected session_class diff outside DR dates: "
                        f"{candle.exchange_local_date} {candle.exchange_local_time}"
                    )
                if not (
                    str(ex["session_class"]) == "unclassified_extended"
                    and candle.session_class == "continuous"
                ):
                    raise RuntimeError(
                        f"Unexpected transition {ex['session_class']} -> {candle.session_class}"
                    )
                dr_updates.append(
                    (
                        int(ex["id"]),
                        candle.exchange_local_date,
                        candle.exchange_local_time,
                        str(ex["session_class"]),
                        candle.session_class,
                    )
                )
                reclass_in_chunk += 1
        dr_chunk_evidence.append(
            {
                "from_date": from_d.isoformat(),
                "to_date": to_d.isoformat(),
                "raw_file_path": raw_rel,
                "manifest_file_path": man_rel,
                "raw_sha256": raw_sha,
                "total_bars_rechecked": len(norm.accepted),
                "reclassified_bars": reclass_in_chunk,
            }
        )

    if len(dr_updates) != 24:
        raise RuntimeError(f"Expected exactly 24 DR split reclassifications, got {len(dr_updates)}")

    # 2. Verify provenance linkage for every quarantine record lacking file paths.
    quar_updates: list[tuple[int, str, str]] = []
    quar_report_rows: list[dict[str, object]] = []
    for qr in src_conn.execute("SELECT * FROM quarantine_records_v2 ORDER BY id"):
        qid = int(qr["id"])
        sha = str(qr["source_raw_sha256"])
        rec_idx = int(qr["source_record_index"])
        ikey = str(qr["instrument_key"])
        b_row = sconn.execute(
            """
            SELECT from_date, to_date, status, last_raw_file_path, last_manifest_file_path
            FROM backfill_chunks WHERE last_raw_sha256=?
            """,
            (sha,),
        ).fetchone()
        if b_row is None:
            raise RuntimeError(f"No backfill_chunks match for quarantine id={qid} sha={sha}")
        raw_rel = str(b_row["last_raw_file_path"])
        man_rel = str(b_row["last_manifest_file_path"])
        raw_bytes, man_json = _verify_manifest_and_raw(data_dir, raw_rel, man_rel, sha, ikey)
        payload = json.loads(raw_bytes.decode("utf-8"))
        row_obj = payload["data"]["candles"][rec_idx]
        compact_row = json.dumps(row_obj, separators=(",", ":"), allow_nan=False)
        if compact_row != str(qr["raw_payload_json"]):
            raise RuntimeError(f"Raw row payload mismatch for quarantine id={qid}")
        if str(row_obj[0]) != str(qr["original_source_timestamp"]):
            raise RuntimeError(f"Timestamp mismatch for quarantine id={qid}")
        if qr["source_raw_file_path"] is None or qr["source_manifest_file_path"] is None:
            quar_updates.append((qid, raw_rel, man_rel))
        quar_report_rows.append(
            {
                "id": qid,
                "trading_symbol": qr["trading_symbol"],
                "instrument_key": ikey,
                "original_source_timestamp": qr["original_source_timestamp"],
                "reason_codes": json.loads(str(qr["reason_codes_json"])),
                "raw_payload_json": qr["raw_payload_json"],
                "source_raw_sha256": sha,
                "source_record_index": rec_idx,
                "source_raw_file_path": raw_rel,
                "source_manifest_file_path": man_rel,
                "manifest_sidecar_sha256": (
                    (data_dir / man_rel)
                    .with_suffix((data_dir / man_rel).suffix + ".sha256")
                    .read_text(encoding="ascii")
                    .strip()
                    .lower()
                ),
                "manifest_retrieved_at_utc": man_json.get("retrieved_at_utc"),
                "verified_links": {
                    "raw_sha256_match": True,
                    "manifest_sidecar_match": True,
                    "manifest_raw_path_match": True,
                    "manifest_instrument_key_match": True,
                    "raw_payload_exact_match": True,
                    "timestamp_exact_match": True,
                },
            }
        )

    before_counts = _count_snapshot(src_conn)
    sconn.close()

    if args.dry_run:
        src_conn.close()
        print(
            json.dumps(
                {
                    "mode": "dry_run",
                    "before_counts": before_counts,
                    "dr_reclassifications_planned": len(dr_updates),
                    "quarantine_provenance_updates_planned": len(quar_updates),
                },
                indent=2,
            )
        )
        return 0

    src_sha_before = _sha256_file(source_db)
    target_db.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = target_db.with_suffix(target_db.suffix + ".tmp")
    if tmp_db.exists():
        tmp_db.unlink()

    dst_conn = sqlite3.connect(str(tmp_db))
    src_conn.backup(dst_conn)
    src_conn.close()

    dst_conn.execute("BEGIN IMMEDIATE")
    try:
        for cid, _, _, old_cls, new_cls in dr_updates:
            cur = dst_conn.execute(
                "UPDATE canonical_candles_v2 SET session_class=? WHERE id=? AND session_class=?",
                (new_cls, cid, old_cls),
            )
            if cur.rowcount != 1:
                raise RuntimeError(f"Failed updating candle id={cid}")
        for qid, raw_rel, man_rel in quar_updates:
            cur = dst_conn.execute(
                "UPDATE quarantine_records_v2 "
                "SET source_raw_file_path=?, source_manifest_file_path=? WHERE id=?",
                (raw_rel, man_rel, qid),
            )
            if cur.rowcount != 1:
                raise RuntimeError(f"Failed updating quarantine id={qid}")
        meta_entries = {
            "data_revision": "v2",
            "migrated_from_file": source_db.name,
            "migrated_from_sha256": src_sha_before,
            "migration_dr_split_reclassified": str(len(dr_updates)),
            "migration_quarantine_provenance_backfilled": str(len(quar_updates)),
            "migrated_at_utc": now_iso,
        }
        for k, v in meta_entries.items():
            dst_conn.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) VALUES (?, ?)", (k, v)
            )
        dst_conn.execute("COMMIT")
    except BaseException:
        dst_conn.execute("ROLLBACK")
        dst_conn.close()
        if tmp_db.exists():
            tmp_db.unlink()
        raise

    quick_check = str(dst_conn.execute("PRAGMA quick_check").fetchone()[0])
    if quick_check != "ok":
        dst_conn.close()
        tmp_db.unlink()
        raise RuntimeError(f"PRAGMA quick_check failed on migrated DB: {quick_check}")
    after_counts = _count_snapshot(dst_conn)
    dst_conn.close()
    tmp_db.replace(target_db)

    src_sha_after = _sha256_file(source_db)
    if src_sha_after != src_sha_before:
        raise RuntimeError("Source v1 DB SHA-256 changed unexpectedly!")
    target_sha = _sha256_file(target_db)

    quar_report = {
        "schema_version": "1.0",
        "generated_at_utc": now_iso,
        "source_db": source_db.name,
        "target_db": target_db.name,
        "quarantine_count": len(quar_report_rows),
        "records": quar_report_rows,
    }
    args.quarantine_report.parent.mkdir(parents=True, exist_ok=True)
    args.quarantine_report.write_text(json.dumps(quar_report, indent=2) + "\n", encoding="utf-8")

    mig_report = {
        "schema_version": "1.0",
        "generated_at_utc": now_iso,
        "source_db": str(source_db),
        "source_db_sha256_before": src_sha_before,
        "source_db_sha256_after": src_sha_after,
        "source_db_immutable_verified": src_sha_before == src_sha_after,
        "target_db": str(target_db),
        "target_db_sha256": target_sha,
        "target_quick_check": quick_check,
        "before_counts": before_counts,
        "after_counts": after_counts,
        "dr_chunk_evidence": dr_chunk_evidence,
        "dr_reclassified_rows": [
            {
                "id": cid,
                "date": d_s,
                "time_ist": t_s,
                "before_session_class": old_c,
                "after_session_class": new_c,
            }
            for cid, d_s, t_s, old_c, new_c in dr_updates
        ],
        "quarantine_provenance_backfilled_count": len(quar_updates),
        "quarantine_report_path": str(args.quarantine_report),
    }
    args.migration_report.parent.mkdir(parents=True, exist_ok=True)
    args.migration_report.write_text(json.dumps(mig_report, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "source_db_immutable_verified": True,
                "source_db_sha256": src_sha_after,
                "target_db_sha256": target_sha,
                "before_counts": before_counts,
                "after_counts": after_counts,
                "dr_reclassified_count": len(dr_updates),
                "quarantine_backfilled_count": len(quar_updates),
                "target_quick_check": quick_check,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
