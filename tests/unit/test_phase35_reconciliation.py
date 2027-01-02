"""Phase 3.5 reconciliation tests: composite calendars, lifecycles, CA register, manifest audit."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from datetime import date, time
from pathlib import Path

import pytest

from fuzzy_journey.data.canonical.models import (
    CANONICAL_SCHEMA_VERSION,
    DEFAULT_NORMALIZATION_VERSION,
    CanonicalCandle,
)
from fuzzy_journey.data.canonical.normalizer import load_phase1_manifest, normalize_raw_artifact
from fuzzy_journey.data.canonical.snapshot import (
    MANIFEST_POLICY_ALLOW_UNSIGNED,
    MANIFEST_POLICY_STRICT,
    MANIFEST_SCOPE_BACKFILL_REFERENCED,
    MANIFEST_TRUST_MIXED,
    ManifestAuditError,
    audit_manifest_directory,
    build_dataset_snapshot,
)
from fuzzy_journey.data.corporate_actions import (
    AdjustmentPolicyError,
    CorporateActionType,
    PriceBasis,
    load_corporate_action_register,
)
from fuzzy_journey.data.ingestion.backfill import (
    BackfillChunk,
    BackfillStateStore,
    ChunkStatus,
)
from fuzzy_journey.data.instruments import (
    LifecycleEvidenceError,
    bind_lifecycles_to_cohort,
    load_lifecycle_registry,
)
from fuzzy_journey.data.storage import SQLiteCanonicalStore
from fuzzy_journey.data.validation import (
    CalendarDayRule,
    CalendarDayType,
    CalendarError,
    CalendarSourceRef,
    CompositeCalendarResolver,
    ScheduleWindowRef,
    TradingCalendarSnapshot,
    evaluate_completeness,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_SNAPSHOT = REPO_ROOT / "scripts" / "build_dataset_snapshot.py"
KEY_REL = "NSE_EQ|INE002A01018"
ISIN_REL = "INE002A01018"
SHA_A = "a" * 64
SHA_B = "b" * 64


def _src(
    source_id: str,
    covered_from: date,
    covered_to: date,
    *,
    review_status: str = "verified",
    sha256: str | None = SHA_A,
) -> CalendarSourceRef:
    return CalendarSourceRef(
        source_id=source_id,
        source_url="https://nsearchives.nseindia.com/content/circulars/TEST.pdf",
        title="Test Circular",
        circular_ref=f"NSE/CMTR/{source_id}",
        published_on=covered_from,
        retrieved_at_utc="2027-01-02T00:00:00+00:00",
        covered_from=covered_from,
        covered_to=covered_to,
        exchange_segment="Capital Market",
        sha256=sha256,
        review_status=review_status,
    )


def _snap(
    version: str,
    start: date,
    end: date,
    *,
    snapshot_id: str | None = None,
    complete: bool = True,
    supersedes_version: str | None = None,
    window_verified: bool = True,
    day_rules: dict[date, CalendarDayRule] | None = None,
) -> TradingCalendarSnapshot:
    src = _src(f"src_{version}", start, end)
    win = ScheduleWindowRef(
        schedule_id=f"sched_{version}",
        version="2.0",
        effective_from=start,
        effective_to=end,
        source_refs=(src.source_id,),
        continuous_start=time(9, 15),
        continuous_end=time(15, 25),
        is_verified=window_verified,
    )
    return TradingCalendarSnapshot(
        exchange="NSE",
        segment="Capital Market",
        calendar_version=version,
        snapshot_id=snapshot_id or f"id_{version}",
        coverage_start=start,
        coverage_end=end,
        timezone="Asia/Kolkata",
        sources=(src,),
        schedule_windows=(win,),
        day_rules=day_rules or {},
        calendar_complete=complete,
        review_status="verified_complete" if complete else "partial",
        supersedes_version=supersedes_version,
    )


def _write_manifest_and_raw(
    data_dir: Path,
    *,
    name: str,
    instrument_key: str = KEY_REL,
    symbol: str = "RELIANCE",
    from_date: str = "2025-12-31",
    to_date: str = "2026-01-02",
    retrieved_at_utc: str = "2027-01-02T06:00:00+00:00",
    rows: list[object] | None = None,
    write_sidecar: bool = True,
    raw_file_rel: str | None = None,
    override_sha: str | None = None,
    override_record_count: int | None = None,
    override_isin: str | None = None,
) -> tuple[Path, Path]:
    raw_rows = (
        rows
        if rows is not None
        else [
            ["2025-12-31T09:15:00+05:30", 100.0, 101.0, 99.0, 100.5, 1000],
            ["2026-01-02T09:15:00+05:30", 101.0, 102.0, 100.0, 101.5, 1200],
        ]
    )
    raw_rel = raw_file_rel or f"raw/upstox/historical/{name}.json"
    raw_path = data_dir / raw_rel
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    raw_bytes = json.dumps({"status": "success", "data": {"candles": raw_rows}}).encode("utf-8")
    raw_path.write_bytes(raw_bytes)
    raw_sha = override_sha or hashlib.sha256(raw_bytes).hexdigest()

    mf_path = data_dir / "manifests" / f"historical_{name}.json"
    mf_path.parent.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, object] = {
        "api_version": "v3",
        "corporate_action_adjustment_status": "unconfirmed",
        "endpoint_identifier": (
            "/v3/historical-candle/{instrument_key}/minutes/{interval}/{to_date}/{from_date}"
        ),
        "exchange_timezone": "Asia/Kolkata",
        "from_date": from_date,
        "instrument_key": instrument_key,
        "interval": "5m",
        "provenance": "unit_test",
        "provider": "upstox",
        "raw_file_path": raw_rel,
        "record_count": len(raw_rows) if override_record_count is None else override_record_count,
        "retrieved_at_utc": retrieved_at_utc,
        "schema_version": "1.0",
        "sha256": raw_sha,
        "symbol": symbol,
        "to_date": to_date,
    }
    if override_isin is not None:
        manifest["isin"] = override_isin
    mf_bytes = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")
    mf_path.write_bytes(mf_bytes)
    if write_sidecar:
        mf_path.with_suffix(mf_path.suffix + ".sha256").write_text(
            hashlib.sha256(mf_bytes).hexdigest() + "\n", encoding="ascii"
        )
    return mf_path, raw_path


def _write_watchlist(path: Path, symbols: list[str]) -> Path:
    path.write_text(
        "schema_version: '1.0'\n"
        "exchange: NSE\n"
        "segment: NSE_EQ\n"
        "instrument_type: EQ\n"
        "default_interval: 5m\n"
        "symbols:\n" + "".join(f"  - {s}\n" for s in symbols),
        encoding="utf-8",
    )
    return path


def _write_bod(path: Path, entries: list[dict[str, object]]) -> tuple[Path, str]:
    raw = json.dumps(entries).encode("utf-8")
    path.write_bytes(raw)
    return path, hashlib.sha256(raw).hexdigest()


@pytest.mark.unit
def test_composite_calendar_year_boundary_supersession_gaps_and_ambiguity() -> None:
    s2025 = _snap("nse_2025_v1", date(2025, 1, 1), date(2025, 12, 31))
    s2026_v1 = _snap("nse_2026_v1", date(2026, 1, 1), date(2026, 12, 31), complete=False)
    special_rule = CalendarDayRule(
        trading_date=date(2026, 11, 8),
        day_type=CalendarDayType.MUHURAT_SESSION.value,
        reason="Test Muhurat Sunday",
        source_refs=("src_nse_2026_v2",),
        continuous_start=time(14, 20),
        continuous_end=time(15, 10),
        cas_continuous_start=time(14, 20),
        cas_continuous_end=time(14, 55),
        closing_auction_start=time(15, 0),
        closing_auction_end=time(15, 10),
        closing_auction_wall_window="15:00-15:15 IST",
        is_verified=True,
    )
    s2026_v2 = _snap(
        "nse_2026_v2",
        date(2026, 1, 1),
        date(2026, 12, 31),
        supersedes_version="nse_2026_v1",
        day_rules={date(2026, 11, 8): special_rule},
    )
    comp = CompositeCalendarResolver([s2025, s2026_v1, s2026_v2])
    assert comp.superseded_versions == ("nse_2026_v1",)
    assert [s.calendar_version for s in comp.active_snapshots] == ["nse_2025_v1", "nse_2026_v2"]
    assert comp.is_complete_for_range(date(2025, 12, 31), date(2026, 1, 2)) == (
        True,
        "VERIFIED_COMPLETE",
    )

    # Special Sunday session resolves; ambiguous CAS date stays NOT_ASSESSED.
    muhurat = comp.resolve_day(date(2026, 11, 8))
    assert muhurat.is_trading_day is True
    assert muhurat.day_type == CalendarDayType.MUHURAT_SESSION.value
    assert muhurat.eligibility_status == "NOT_ASSESSED"

    # Missing year gap never assumes weekday is a trading day.
    s2027 = _snap("nse_2027_v1", date(2027, 1, 1), date(2027, 12, 31))
    gapped = CompositeCalendarResolver([s2025, s2027])
    ok, reason = gapped.is_complete_for_range(date(2025, 12, 30), date(2027, 1, 2))
    assert ok is False
    assert "MISSING_CALENDAR_COVERAGE(2026-01-01..2026-12-31)" in reason
    missing_day = gapped.resolve_day(date(2026, 6, 1))  # Monday!
    assert missing_day.is_trading_day is False
    assert missing_day.is_verified is False

    # Unverified schedule window blocks completeness even inside covered span.
    s_unver = _snap(
        "nse_2026_unver",
        date(2026, 1, 1),
        date(2026, 12, 31),
        complete=False,
        window_verified=False,
    )
    comp_unver = CompositeCalendarResolver([s2025, s_unver])
    ok_u, reason_u = comp_unver.is_complete_for_range(date(2025, 12, 31), date(2026, 1, 2))
    assert ok_u is False
    assert "UNVERIFIED_SCHEDULE_WINDOWS" in reason_u

    # Ambiguous overlapping non-superseding snapshots fail closed.
    s_other = _snap("nse_2026_alt", date(2026, 6, 1), date(2026, 12, 31))
    with pytest.raises(CalendarError, match="Ambiguous overlapping"):
        CompositeCalendarResolver([s2026_v2, s_other])

    # Supersession cycle fails closed.
    c1 = _snap("c1", date(2026, 1, 1), date(2026, 12, 31), supersedes_version="c2")
    c2 = _snap("c2", date(2026, 1, 1), date(2026, 12, 31), supersedes_version="c1")
    with pytest.raises(CalendarError, match="Supersession cycle"):
        CompositeCalendarResolver([c1, c2])


@pytest.mark.unit
def test_composite_calendar_completeness_propagates_partial_and_unverified_counts() -> None:
    s2025 = _snap("nse_2025_v1", date(2025, 1, 1), date(2025, 12, 31))
    s2026_unver = _snap(
        "nse_2026_part",
        date(2026, 1, 1),
        date(2026, 12, 31),
        complete=False,
        window_verified=False,
    )
    comp = CompositeCalendarResolver([s2025, s2026_unver])
    candle = CanonicalCandle(
        exchange="NSE",
        segment="NSE_EQ",
        instrument_key=KEY_REL,
        trading_symbol="RELIANCE",
        interval="5m",
        bar_start_utc="2026-01-02T03:45:00+00:00",
        bar_end_utc="2026-01-02T03:50:00+00:00",
        exchange_local_date="2026-01-02",
        exchange_local_time="09:15:00",
        original_source_timestamp="2026-01-02T09:15:00+05:30",
        open=100.0,
        high=101.0,
        low=99.0,
        close=100.5,
        volume=0,
        open_interest=None,
        session_class="continuous",
        session_classification_version="2.0",
        session_schedule_id="sched_nse_2026_part",
        cas_eligible_status="missing",
        historical_cas_eligibility_status="NOT_APPLICABLE",
        provider="upstox",
        source_raw_sha256=SHA_A,
        source_record_index=0,
        ingested_at_utc="2027-01-02T00:00:00+00:00",
        corporate_action_adjustment_status="unconfirmed",
        normalization_version=DEFAULT_NORMALIZATION_VERSION,
        schema_version=CANONICAL_SCHEMA_VERSION,
        quality_flags=("ZERO_VOLUME",),
    )
    rep = evaluate_completeness(
        instrument_key=KEY_REL,
        interval="5m",
        from_date=date(2025, 12, 31),
        to_date=date(2026, 1, 2),
        candles=[candle],
        calendar_snapshot=comp,
    )
    assert rep.final_status in {"INCOMPLETE", "NOT_ASSESSED"}
    assert rep.final_status != "COMPLETE"
    assert rep.observed_valid_bar_count == 1
    assert rep.zero_volume_valid_bar_count == 1


@pytest.mark.unit
def test_lifecycle_registry_validation_and_cohort_binding(tmp_path: Path) -> None:
    good = tmp_path / "lc_good.json"
    good.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "records": [
                    {
                        "instrument_key": KEY_REL,
                        "isin": ISIN_REL,
                        "listing_date": None,
                        "delisting_date": None,
                        "verified": False,
                        "source": "not_archived_yet",
                        "source_sha256": None,
                        "retrieved_at_utc": None,
                        "identity_changes": [],
                        "notes": "Unverified placeholder.",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    loaded = load_lifecycle_registry([good])
    bound = bind_lifecycles_to_cohort(loaded, [KEY_REL])
    assert bound[KEY_REL].has_verified_provenance is False

    with pytest.raises(LifecycleEvidenceError, match="Missing lifecycle"):
        bind_lifecycles_to_cohort(loaded, [KEY_REL, "NSE_EQ|INE009A01021"])
    with pytest.raises(LifecycleEvidenceError, match="Unexpected lifecycle"):
        bind_lifecycles_to_cohort(loaded, [])

    bad_cases: list[tuple[dict[str, object], str]] = [
        ({"instrument_key": KEY_REL, "isin": "INE009A01021", "verified": False}, "ISIN"),
        ({"instrument_key": KEY_REL, "verified": "false"}, "actual bool"),
        ({"instrument_key": KEY_REL, "verified": False, "listing_date": "2026-13-01"}, "date"),
        (
            {
                "instrument_key": KEY_REL,
                "verified": False,
                "listing_date": "2026-02-01",
                "delisting_date": "2026-01-01",
            },
            "precede",
        ),
        (
            {
                "instrument_key": KEY_REL,
                "verified": False,
                "retrieved_at_utc": "2027-01-02T00:00:00",
            },
            "timezone-aware UTC",
        ),
        (
            {
                "instrument_key": KEY_REL,
                "verified": True,
                "source": "nse_pdf",
                "source_sha256": None,
                "retrieved_at_utc": "2027-01-02T00:00:00+00:00",
            },
            "lacks source",
        ),
    ]
    for idx, (payload, pattern) in enumerate(bad_cases):
        p = tmp_path / f"bad_{idx}.json"
        p.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(LifecycleEvidenceError, match=pattern):
            load_lifecycle_registry([p])

    dup = tmp_path / "dup.json"
    dup.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "records": [
                    {"instrument_key": KEY_REL, "verified": False},
                    {"instrument_key": KEY_REL, "verified": False},
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(LifecycleEvidenceError, match="Duplicate lifecycle"):
        load_lifecycle_registry([dup])


@pytest.mark.unit
def test_corporate_action_register_validation_and_unknown_type(tmp_path: Path) -> None:
    reg_path = tmp_path / "ca.json"
    reg_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "coverage_from": "2026-01-01",
                "coverage_to": "2026-12-31",
                "coverage_complete": False,
                "coverage_notes": "Partial API probe only.",
                "provider_policy_status": "UNCONFIRMED",
                "events": [
                    {
                        "event_id": "evt_1",
                        "instrument_key": KEY_REL,
                        "isin": ISIN_REL,
                        "source_native_type": "WeirdVendorAction",
                        "normalized_type": "weird_vendor_action",
                        "ex_date": "2026-06-05",
                        "source_name": "upstox_ca_api",
                        "source_url": "https://api.upstox.com/v2/fundamentals/INE002A01018/corporate-actions",
                        "source_sha256": SHA_A,
                        "retrieved_at_utc": "2027-01-02T06:00:00+00:00",
                        "verified": False,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    reg = load_corporate_action_register(reg_path)
    assert reg.provider_policy_status == PriceBasis.UNCONFIRMED
    assert reg.events[0].normalized_type == CorporateActionType.OTHER
    assert reg.events[0].source_native_type == "WeirdVendorAction"
    assert reg.coverage_covers(date(2022, 1, 1), date(2026, 12, 31)) is False

    # Reject verified=true on unmapped normalized_type.
    bad_verified = tmp_path / "ca_bad_verified.json"
    data = json.loads(reg_path.read_text(encoding="utf-8"))
    data["events"][0]["verified"] = True
    bad_verified.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(AdjustmentPolicyError, match="unmapped normalized_type"):
        load_corporate_action_register(bad_verified)

    # Reject wrong ISIN and coverage_complete=true with unverified events.
    data2 = json.loads(reg_path.read_text(encoding="utf-8"))
    data2["events"][0]["isin"] = "INE009A01021"
    p2 = tmp_path / "ca_bad_isin.json"
    p2.write_text(json.dumps(data2), encoding="utf-8")
    with pytest.raises(AdjustmentPolicyError, match="ISIN"):
        load_corporate_action_register(p2)

    data3 = json.loads(reg_path.read_text(encoding="utf-8"))
    data3["coverage_complete"] = True
    p3 = tmp_path / "ca_bad_cov.json"
    p3.write_text(json.dumps(data3), encoding="utf-8")
    with pytest.raises(AdjustmentPolicyError, match="coverage_complete=true"):
        load_corporate_action_register(p3)


@pytest.mark.unit
def test_manifest_audit_strict_and_adversarial_cases(tmp_path: Path) -> None:
    d_good = tmp_path / "good"
    mf1, _ = _write_manifest_and_raw(
        d_good, name="m1", retrieved_at_utc="2027-01-02T06:00:00+00:00"
    )
    _write_manifest_and_raw(d_good, name="m2", retrieved_at_utc="2027-01-02T07:00:00+00:00")
    res = audit_manifest_directory(data_dir=d_good, trust_policy=MANIFEST_POLICY_STRICT)
    assert len(res.accepted) == 2
    assert res.duplicate_delivery_count == 1
    assert res.rejected == ()

    # Unsigned legacy rejected in strict, explicitly labeled in allow-unsigned-legacy.
    d_uns = tmp_path / "uns"
    _write_manifest_and_raw(
        d_uns, name="signed", write_sidecar=True, retrieved_at_utc="2027-01-02T06:00:00+00:00"
    )
    _write_manifest_and_raw(
        d_uns, name="legacy", write_sidecar=False, retrieved_at_utc="2027-01-02T07:00:00+00:00"
    )
    with pytest.raises(ManifestAuditError):
        audit_manifest_directory(data_dir=d_uns, trust_policy=MANIFEST_POLICY_STRICT)
    res_uns = audit_manifest_directory(data_dir=d_uns, trust_policy=MANIFEST_POLICY_ALLOW_UNSIGNED)
    assert res_uns.integrity_status == MANIFEST_TRUST_MIXED
    assert len(res_uns.accepted_unsigned_legacy_paths) == 1

    # backfill-referenced excludes unreferenced explicitly without silent skipping.
    res_scope = audit_manifest_directory(
        data_dir=d_uns,
        trust_policy=MANIFEST_POLICY_STRICT,
        scope=MANIFEST_SCOPE_BACKFILL_REFERENCED,
        referenced_manifest_paths=["manifests/historical_signed.json"],
    )
    assert len(res_scope.accepted) == 1
    assert len(res_scope.unreferenced_excluded) == 1
    assert res_scope.unreferenced_excluded[0]["path"] == "manifests/historical_legacy.json"

    # Tampered raw bytes rejected.
    d_tamp = tmp_path / "tamp"
    _, raw_tamp = _write_manifest_and_raw(d_tamp, name="t1")
    raw_tamp.write_bytes(raw_tamp.read_bytes() + b" ")
    with pytest.raises(ManifestAuditError, match="SHA256 mismatch"):
        audit_manifest_directory(data_dir=d_tamp)

    # Bad sidecar rejected.
    d_sc = tmp_path / "sc"
    mf_sc, _ = _write_manifest_and_raw(d_sc, name="s1")
    mf_sc.with_suffix(mf_sc.suffix + ".sha256").write_text("0" * 64 + "\n", encoding="ascii")
    with pytest.raises(ManifestAuditError, match="sidecar mismatch"):
        audit_manifest_directory(data_dir=d_sc)

    # Path traversal rejected.
    d_trav = tmp_path / "trav"
    _write_manifest_and_raw(d_trav, name="p1", raw_file_rel="../escape.json")
    with pytest.raises(ManifestAuditError, match="escapes"):
        audit_manifest_directory(data_dir=d_trav)

    # Malformed date, mismatched ISIN, record_count mismatch, invalid JSON, duplicate delivery.
    for label, kwargs in [
        ("bad_date", {"from_date": "2026-13-40"}),
        ("bad_isin", {"override_isin": "INE009A01021"}),
        ("bad_cnt", {"override_record_count": 99}),
    ]:
        dd = tmp_path / label
        _write_manifest_and_raw(dd, name=label, **kwargs)  # type: ignore[arg-type]
        with pytest.raises(ManifestAuditError):
            audit_manifest_directory(data_dir=dd)

    d_json = tmp_path / "bad_json"
    (d_json / "manifests").mkdir(parents=True)
    (d_json / "manifests" / "historical_broken.json").write_text("{not-json", encoding="utf-8")
    with pytest.raises(ManifestAuditError, match="Malformed"):
        audit_manifest_directory(data_dir=d_json)

    d_dup = tmp_path / "dup_exact"
    _write_manifest_and_raw(d_dup, name="a", retrieved_at_utc="2027-01-02T06:00:00+00:00")
    _write_manifest_and_raw(d_dup, name="b", retrieved_at_utc="2027-01-02T06:00:00+00:00")
    with pytest.raises(ManifestAuditError, match="Duplicate manifest delivery"):
        audit_manifest_directory(data_dir=d_dup)

    # Keep flake unused warning clear.
    assert mf1.is_file()


@pytest.mark.integration
def test_snapshot_cli_wires_composite_calendar_lifecycle_ca_bod_and_manifest_policy(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    mf_path, raw_path = _write_manifest_and_raw(data_dir, name="cli_rel")
    bod_path, bod_sha = _write_bod(
        tmp_path / "bod.json",
        [
            {
                "segment": "NSE_EQ",
                "instrument_type": "EQ",
                "exchange": "NSE",
                "instrument_key": KEY_REL,
                "isin": ISIN_REL,
                "trading_symbol": "RELIANCE",
                "name": "Reliance Industries",
                "tick_size": 10.0,
                "lot_size": 1,
                "cas_eligible": True,
            }
        ],
    )
    wl_path = _write_watchlist(tmp_path / "wl.yaml", ["RELIANCE"])
    db_path = data_dir / "canonical" / "test.sqlite3"
    state_db = data_dir / "canonical" / "state.sqlite3"
    src = load_phase1_manifest(mf_path, data_dir=data_dir)
    batch = normalize_raw_artifact(
        src, raw_path.read_bytes(), ingested_at_utc="2027-01-02T06:05:00+00:00"
    )
    with SQLiteCanonicalStore(db_path) as store:
        store.ingest_batch(batch)
    with BackfillStateStore(state_db) as st:
        st.record_outcome(
            provider="upstox",
            instrument_key=KEY_REL,
            interval="5m",
            chunk=BackfillChunk(from_date=date(2025, 12, 31), to_date=date(2026, 1, 2)),
            status=ChunkStatus.SUCCEEDED,
            attempted_at_utc="2027-01-02T06:00:00+00:00",
            http_status=200,
            raw_sha256=src.raw_sha256,
            raw_file_path=src.raw_file_path,
            manifest_file_path=src.manifest_file_path,
            retrieved_at_utc=src.retrieved_at_utc,
        )

    cal_2025 = tmp_path / "cal_2025.json"
    cal_2026_v1 = tmp_path / "cal_2026_v1.json"
    cal_2026_v2 = tmp_path / "cal_2026_v2.json"
    cal_2025.write_text(json.dumps(_snap("y2025", date(2025, 1, 1), date(2025, 12, 31)).to_dict()))
    cal_2026_v1.write_text(
        json.dumps(
            _snap("y2026_v1", date(2026, 1, 1), date(2026, 12, 31), complete=False).to_dict()
        )
    )
    cal_2026_v2.write_text(
        json.dumps(
            _snap(
                "y2026_v2",
                date(2026, 1, 1),
                date(2026, 12, 31),
                supersedes_version="y2026_v1",
                complete=False,
                window_verified=False,
            ).to_dict()
        )
    )
    lc_path = tmp_path / "lc.json"
    lc_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "records": [{"instrument_key": KEY_REL, "isin": ISIN_REL, "verified": False}],
            }
        )
    )
    ca_path = tmp_path / "ca.json"
    ca_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "coverage_from": "2026-01-01",
                "coverage_to": "2026-12-31",
                "coverage_complete": False,
                "coverage_notes": "Partial.",
                "provider_policy_status": "UNCONFIRMED",
                "events": [
                    {
                        "event_id": "e1",
                        "instrument_key": KEY_REL,
                        "isin": ISIN_REL,
                        "source_native_type": "Dividend",
                        "normalized_type": "cash_dividend",
                        "ex_date": "2026-06-05",
                        "cash_amount": 6.0,
                        "currency": "INR",
                        "source_name": "upstox",
                        "source_url": "https://api.upstox.com/test",
                        "source_sha256": SHA_B,
                        "retrieved_at_utc": "2027-01-02T06:00:00+00:00",
                        "verified": False,
                    }
                ],
            }
        )
    )

    out_json = tmp_path / "snap.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_SNAPSHOT),
            "--data-dir",
            str(data_dir),
            "--db-path",
            str(db_path),
            "--state-db",
            str(state_db),
            "--watchlist",
            str(wl_path),
            "--from-date",
            "2025-12-31",
            "--to-date",
            "2026-01-02",
            "--calendar-snapshot",
            str(cal_2025),
            "--calendar-snapshot",
            str(cal_2026_v1),
            "--calendar-snapshot",
            str(cal_2026_v2),
            "--lifecycle-json",
            str(lc_path),
            "--corporate-action-register",
            str(ca_path),
            "--instrument-master-raw",
            str(bod_path),
            "--expected-bod-sha256",
            bod_sha,
            "--output-json",
            str(out_json),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1, proc.stderr
    snap = json.loads(out_json.read_text(encoding="utf-8"))
    assert snap["final_gate_status"] == "BLOCKED"
    assert snap["superseded_calendar_versions"] == ["y2026_v1"]
    assert snap["corporate_actions_count"] == 1
    assert snap["lifecycle_records_count"] == 1
    assert snap["lifecycle_verified_count"] == 0
    assert snap["bod_master_sha256"] == bod_sha
    assert snap["manifest_inventory"]["rejected_count"] == 0
    assert "CALENDAR_INCOMPLETE" in snap["snapshot_blocking_reasons"]
    assert "CORPORATE_ACTION_COVERAGE_INCOMPLETE" in snap["snapshot_blocking_reasons"]
    assert "LIFECYCLE_UNVERIFIED" in snap["snapshot_blocking_reasons"]
    assert "PROVIDER_PRICE_BASIS_UNCONFIRMED" in snap["snapshot_blocking_reasons"]
    assert "TICK_SIZE_UNIT_UNCONFIRMED" in snap["snapshot_blocking_reasons"]

    # Missing watchlist symbol against BOD fails closed with exit 2.
    wl_missing = _write_watchlist(tmp_path / "wl_missing.yaml", ["NOSUCHSYM"])
    proc_bad = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_SNAPSHOT),
            "--data-dir",
            str(data_dir),
            "--db-path",
            str(db_path),
            "--watchlist",
            str(wl_missing),
            "--from-date",
            "2025-12-31",
            "--to-date",
            "2026-01-02",
            "--instrument-master-raw",
            str(bod_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_bad.returncode == 2
    assert "NOSUCHSYM" in proc_bad.stderr


@pytest.mark.unit
def test_snapshot_blocks_when_raw_or_manifest_lineage_missing() -> None:
    candle = CanonicalCandle(
        exchange="NSE",
        segment="NSE_EQ",
        instrument_key=KEY_REL,
        trading_symbol="RELIANCE",
        interval="5m",
        bar_start_utc="2026-12-07T03:45:00+00:00",
        bar_end_utc="2026-12-07T03:50:00+00:00",
        exchange_local_date="2026-12-07",
        exchange_local_time="09:15:00",
        original_source_timestamp="2026-12-07T09:15:00+05:30",
        open=100.0,
        high=101.0,
        low=99.0,
        close=100.5,
        volume=100,
        open_interest=None,
        session_class="continuous",
        session_classification_version="2.0",
        session_schedule_id="nse_eq_unconfirmed_cas_revised_v2",
        cas_eligible_status="missing",
        historical_cas_eligibility_status="NOT_ASSESSED",
        provider="upstox",
        source_raw_sha256=SHA_A,
        source_record_index=0,
        ingested_at_utc="2027-01-02T00:00:00+00:00",
        corporate_action_adjustment_status="unconfirmed",
        normalization_version=DEFAULT_NORMALIZATION_VERSION,
        schema_version=CANONICAL_SCHEMA_VERSION,
        quality_flags=(),
    )
    snap = build_dataset_snapshot(
        provider="upstox",
        endpoint_identifier="/v3/historical-candle/{instrument_key}/minutes/{interval}/{to_date}/{from_date}",
        interval="5m",
        requested_from_date="2026-12-07",
        requested_to_date="2026-12-07",
        cohort=[{"instrument_key": KEY_REL, "isin": ISIN_REL, "trading_symbol": "RELIANCE"}],
        raw_artifact_sha256s=(),
        manifest_semantic_sha256s=(),
        candles=[candle],
    )
    reasons = snap.payload["snapshot_blocking_reasons"]
    assert isinstance(reasons, list)
    assert "RAW_OR_MANIFEST_LINEAGE_MISSING" in reasons
    assert "CORPORATE_ACTION_REGISTER_MISSING" in reasons
