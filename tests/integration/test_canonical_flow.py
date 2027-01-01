"""Mocked integration tests for Phase 2 offline canonical normalization CLI (no tokens/API)."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CLI_SCRIPT = REPO_ROOT / "scripts" / "normalize_canonical.py"
ENDPOINT_TEMPLATE = (
    "/v3/historical-candle/{instrument_key}/minutes/{interval}/{to_date}/{from_date}"
)


def _write_manifest_sidecar(path: Path) -> None:
    manifest_bytes = path.read_bytes()
    path.with_suffix(path.suffix + ".sha256").write_text(
        hashlib.sha256(manifest_bytes).hexdigest() + "\n", encoding="ascii"
    )


@pytest.mark.integration
def test_normalize_cli_dry_run_idempotency_manifest_and_no_token_needed(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    raw_rel = Path("raw/upstox/historical/NSE_EQ_INE002A01018_5m_2026-12-07_2026-12-07.json")
    raw_path = data_dir / raw_rel
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        ["2026-12-07T09:15:00+05:30", 100.0, 101.0, 99.0, 100.5, 500, 0],
        ["2026-12-07T09:20:00+05:30", 100.5, 100.5, 100.5, 100.5, 0, 0],  # zero-vol preserved
        ["2026-12-07T15:30:00+05:30", 100.5, 100.5, 100.5, 100.5, 0, 0],  # unconfirmed CAS window
    ]
    raw_bytes = json.dumps({"status": "success", "data": {"candles": rows}}).encode("utf-8")
    raw_path.write_bytes(raw_bytes)
    raw_sha = hashlib.sha256(raw_bytes).hexdigest()

    manifest_path = data_dir / "manifests" / "hist.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(
            {
                "provider": "upstox",
                "api_version": "v3",
                "endpoint_identifier": ENDPOINT_TEMPLATE,
                "instrument_key": "NSE_EQ|INE002A01018",
                "symbol": "RELIANCE",
                "interval": "5m",
                "from_date": "2026-12-07",
                "to_date": "2026-12-07",
                "retrieved_at_utc": "2026-12-31T15:00:00+00:00",
                "exchange_timezone": "Asia/Kolkata",
                "record_count": len(rows),
                "sha256": raw_sha,
                "schema_version": "1.0",
                "corporate_action_adjustment_status": "unconfirmed",
                "provenance": "Integration test fixture; private research only.",
                "raw_file_path": str(raw_rel),
                "cas_eligible_at_retrieval": True,
                "cas_eligible_status": "eligible",
                "cas_eligible_as_of_date": "2026-12-31",
            }
        ),
        encoding="utf-8",
    )
    _write_manifest_sidecar(manifest_path)

    clean_env = {"PATH": "/usr/bin:/bin"}  # Zero Upstox tokens present.

    # 1. Dry-run creates neither DB nor canonical manifest.
    res_dry = subprocess.run(
        [
            sys.executable,
            str(CLI_SCRIPT),
            "--manifest",
            str(manifest_path),
            "--data-dir",
            str(data_dir),
            "--calendar-file",
            str(REPO_ROOT / "configs" / "nse_equity_calendar_2027_partial.json"),
            "--allow-quarantine",
            "--dry-run",
        ],
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_dry.returncode == 0, res_dry.stderr
    dry_out = json.loads(res_dry.stdout)
    assert dry_out["status"] == "DRY_RUN"
    assert dry_out["database_modified"] is False
    assert dry_out["accepted_inserted"] == 2
    assert dry_out["quarantined"] == 1
    assert dry_out["canonical_manifest_path"] is None
    db_path = data_dir / "canonical" / "fuzzy_journey.sqlite3"
    assert not db_path.exists()

    # 2. Real run persists canonically and emits relative-path manifest (no absolute home paths).
    res_run = subprocess.run(
        [
            sys.executable,
            str(CLI_SCRIPT),
            "--manifest",
            str(manifest_path),
            "--data-dir",
            str(data_dir),
            "--allow-quarantine",
        ],
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_run.returncode == 0, res_run.stderr
    out = json.loads(res_run.stdout)
    assert out["status"] == "COMPLETED_WITH_QUARANTINE"
    assert out["accepted_inserted"] == 2
    assert out["zero_volume_accepted"] == 1
    assert out["quarantined"] == 1
    assert out["database_modified"] is True
    assert db_path.is_file()
    out_manifest = data_dir / str(out["canonical_manifest_path"])
    assert out_manifest.is_file()
    manifest_text = out_manifest.read_text(encoding="utf-8")
    assert str(tmp_path) not in manifest_text
    assert "token" not in manifest_text.lower()

    # 3. Repeated identical run is idempotent.
    res_replay = subprocess.run(
        [
            sys.executable,
            str(CLI_SCRIPT),
            "--manifest",
            str(manifest_path),
            "--data-dir",
            str(data_dir),
            "--allow-quarantine",
        ],
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_replay.returncode == 0, res_replay.stderr
    replay = json.loads(res_replay.stdout)
    assert replay["accepted_inserted"] == 0
    assert replay["duplicate_unchanged"] == 2
    assert raw_path.read_bytes() == raw_bytes


@pytest.mark.integration
def test_normalize_cli_refuses_corrupt_raw_file_without_creating_db(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    raw_rel = Path("raw/upstox/historical/tampered.json")
    raw_path = data_dir / raw_rel
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    raw_path.write_bytes(b'{"status":"success","data":{"candles":[]}}')
    manifest_path = data_dir / "manifests" / "hist.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(
            {
                "provider": "upstox",
                "api_version": "v3",
                "endpoint_identifier": ENDPOINT_TEMPLATE,
                "instrument_key": "NSE_EQ|INE002A01018",
                "symbol": "RELIANCE",
                "interval": "5m",
                "from_date": "2026-12-07",
                "to_date": "2026-12-07",
                "retrieved_at_utc": "2026-12-31T15:00:00+00:00",
                "exchange_timezone": "Asia/Kolkata",
                "record_count": 0,
                "sha256": "f" * 64,
                "schema_version": "1.0",
                "corporate_action_adjustment_status": "unconfirmed",
                "provenance": "tampered fixture",
                "raw_file_path": str(raw_rel),
            }
        ),
        encoding="utf-8",
    )
    _write_manifest_sidecar(manifest_path)

    res = subprocess.run(
        [
            sys.executable,
            str(CLI_SCRIPT),
            "--manifest",
            str(manifest_path),
            "--data-dir",
            str(data_dir),
        ],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 1
    assert "SHA256 mismatch" in res.stderr
    assert not (data_dir / "canonical" / "fuzzy_journey.sqlite3").exists()


@pytest.mark.integration
def test_normalize_cli_rejects_non_ist_manifest_timezone_without_creating_db(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    raw_rel = Path("raw/upstox/historical/utc_manifest.json")
    raw_path = data_dir / raw_rel
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    raw_bytes = json.dumps(
        {
            "status": "success",
            "data": {"candles": [["2026-12-07T09:15:00+00:00", 100.0, 101.0, 99.0, 100.5, 500]]},
        }
    ).encode("utf-8")
    raw_path.write_bytes(raw_bytes)
    manifest_path = data_dir / "manifests" / "utc_hist.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(
            {
                "provider": "upstox",
                "api_version": "v3",
                "endpoint_identifier": ENDPOINT_TEMPLATE,
                "instrument_key": "NSE_EQ|INE002A01018",
                "symbol": "RELIANCE",
                "interval": "5m",
                "from_date": "2026-12-07",
                "to_date": "2026-12-07",
                "retrieved_at_utc": "2026-12-31T15:00:00+00:00",
                "exchange_timezone": "UTC",
                "record_count": 1,
                "sha256": hashlib.sha256(raw_bytes).hexdigest(),
                "schema_version": "1.0",
                "corporate_action_adjustment_status": "unconfirmed",
                "provenance": "non-IST manifest fixture",
                "raw_file_path": str(raw_rel),
            }
        ),
        encoding="utf-8",
    )
    _write_manifest_sidecar(manifest_path)

    res = subprocess.run(
        [
            sys.executable,
            str(CLI_SCRIPT),
            "--manifest",
            str(manifest_path),
            "--data-dir",
            str(data_dir),
        ],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 1
    assert "Asia/Kolkata" in res.stderr
    assert not (data_dir / "canonical" / "fuzzy_journey.sqlite3").exists()


@pytest.mark.integration
def test_gitignore_blocks_sqlite_and_wal_and_no_market_data_tracked() -> None:
    git_exe = shutil.which("git")
    assert git_exe is not None
    for sample in (
        "data/canonical/fuzzy_journey.sqlite3",
        "data/canonical/fuzzy_journey.sqlite3-wal",
        "data/canonical/fuzzy_journey.sqlite3-shm",
        "local.sqlite3",
        "local.db-wal",
        ".env",
    ):
        chk = subprocess.run(
            [git_exe, "check-ignore", "-q", sample],
            cwd=REPO_ROOT,
            check=False,
        )
        assert chk.returncode == 0, f"Expected {sample} to be gitignored"
