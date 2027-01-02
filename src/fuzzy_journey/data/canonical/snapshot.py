"""Deterministic, hash-addressable dataset snapshot manifest/index (Phase 3.5)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from fuzzy_journey.data.canonical.models import (
    CANONICAL_SCHEMA_VERSION,
    DEFAULT_NORMALIZATION_VERSION,
    MANIFEST_TRUST_TAMPER_EVIDENT,
    MANIFEST_TRUST_UNSIGNED_LEGACY,
    CanonicalCandle,
    CanonicalObservationRecord,
    ObservationRevisionRecord,
    SourceManifestRef,
)
from fuzzy_journey.data.canonical.normalizer import (
    RawArtifactVerificationError,
    load_phase1_manifest,
    resolve_and_verify_raw_artifact,
)
from fuzzy_journey.data.corporate_actions.models import (
    CorporateActionEvent,
    PriceBasis,
    resolve_price_basis,
)
from fuzzy_journey.data.corporate_actions.register import CorporateActionRegister
from fuzzy_journey.data.ingestion.backfill import BackfillChunkRecord
from fuzzy_journey.data.ingestion.pipeline import write_manifest_artifact
from fuzzy_journey.data.models import InstrumentLifecycle, InstrumentRecord
from fuzzy_journey.data.validation.calendar import (
    CompositeCalendarResolver,
    TradingCalendarSnapshot,
)
from fuzzy_journey.data.validation.completeness import CompletenessReport
from fuzzy_journey.features.config import (
    FEATURE_ENGINE_VERSION,
    FEATURE_SCHEMA_VERSION,
    FeatureConfig,
)

DATASET_SNAPSHOT_SCHEMA_VERSION = "1.1"
UNIVERSE_POLICY_FIXED_SAMPLE = "fixed_engineering_sample_not_survivorship_free"
MANIFEST_TRUST_MIXED = "MIXED_TAMPER_EVIDENT_AND_UNSIGNED_LEGACY"
MANIFEST_POLICY_STRICT = "strict"
MANIFEST_POLICY_ALLOW_UNSIGNED = "allow-unsigned-legacy"
MANIFEST_SCOPE_ALL = "all"
MANIFEST_SCOPE_BACKFILL_REFERENCED = "backfill-referenced"


class ManifestAuditError(RawArtifactVerificationError):
    """Raised when strict manifest auditing rejects one or more manifest candidates."""

    def __init__(self, message: str, *, audit_result: ManifestAuditResult) -> None:
        super().__init__(message)
        self.audit_result = audit_result


@dataclass(frozen=True)
class ManifestAuditResult:
    """Complete, zero-silent-skip audit inventory of historical manifest candidates."""

    trust_policy: str
    scope: str
    candidates_total: int
    accepted: tuple[SourceManifestRef, ...]
    accepted_tamper_evident_paths: tuple[str, ...]
    accepted_unsigned_legacy_paths: tuple[str, ...]
    duplicate_delivery_count: int
    unreferenced_excluded: tuple[Mapping[str, object], ...]
    rejected: tuple[Mapping[str, str], ...]

    @property
    def raw_sha256s(self) -> tuple[str, ...]:
        return tuple(sorted({ref.raw_sha256.lower() for ref in self.accepted}))

    @property
    def manifest_semantic_sha256s(self) -> tuple[str, ...]:
        return tuple(sorted({ref.manifest_semantic_sha256.lower() for ref in self.accepted}))

    @property
    def integrity_status(self) -> str:
        if self.accepted_tamper_evident_paths and self.accepted_unsigned_legacy_paths:
            return MANIFEST_TRUST_MIXED
        if self.accepted_unsigned_legacy_paths:
            return MANIFEST_TRUST_UNSIGNED_LEGACY
        return MANIFEST_TRUST_TAMPER_EVIDENT

    def to_inventory_dict(self) -> dict[str, object]:
        return {
            "trust_policy": self.trust_policy,
            "scope": self.scope,
            "candidates_total": self.candidates_total,
            "accepted_count": len(self.accepted),
            "accepted_tamper_evident_count": len(self.accepted_tamper_evident_paths),
            "accepted_unsigned_legacy_count": len(self.accepted_unsigned_legacy_paths),
            "duplicate_delivery_count": self.duplicate_delivery_count,
            "unreferenced_excluded_count": len(self.unreferenced_excluded),
            "rejected_count": len(self.rejected),
            "integrity_status": self.integrity_status,
            "unsigned_legacy_paths": list(self.accepted_unsigned_legacy_paths),
            "unreferenced_excluded": [dict(item) for item in self.unreferenced_excluded],
            "rejected": [dict(item) for item in self.rejected],
        }


def audit_manifest_directory(
    *,
    data_dir: Path,
    trust_policy: str = MANIFEST_POLICY_STRICT,
    scope: str = MANIFEST_SCOPE_ALL,
    referenced_manifest_paths: Collection[str] | None = None,
    instruments: Sequence[InstrumentRecord] | None = None,
    expected_bod_master_sha256: str | None = None,
    bod_master_raw_path: Path | None = None,
) -> ManifestAuditResult:
    """Strictly verify every historical manifest candidate with zero silent skips."""
    if trust_policy not in {MANIFEST_POLICY_STRICT, MANIFEST_POLICY_ALLOW_UNSIGNED}:
        raise ValueError(
            f"Unsupported manifest trust_policy {trust_policy!r}; "
            f"expected {MANIFEST_POLICY_STRICT!r} or {MANIFEST_POLICY_ALLOW_UNSIGNED!r}."
        )
    if scope not in {MANIFEST_SCOPE_ALL, MANIFEST_SCOPE_BACKFILL_REFERENCED}:
        raise ValueError(
            f"Unsupported manifest scope {scope!r}; "
            f"expected {MANIFEST_SCOPE_ALL!r} or {MANIFEST_SCOPE_BACKFILL_REFERENCED!r}."
        )
    if scope == MANIFEST_SCOPE_BACKFILL_REFERENCED and referenced_manifest_paths is None:
        raise ValueError("manifest scope 'backfill-referenced' requires referenced_manifest_paths.")

    manifests_dir = data_dir / "manifests"
    resolved_data_dir = data_dir.resolve()
    candidates = (
        sorted(
            p
            for p in manifests_dir.glob("historical_*.json")
            if not p.name.endswith(".validation.json")
        )
        if manifests_dir.is_dir()
        else []
    )
    referenced_set: set[str] | None = None
    if referenced_manifest_paths is not None:
        referenced_set = {Path(p).as_posix() for p in referenced_manifest_paths}

    accepted: list[SourceManifestRef] = []
    tamper_evident_paths: list[str] = []
    unsigned_legacy_paths: list[str] = []
    unreferenced_excluded: list[Mapping[str, object]] = []
    rejected: list[Mapping[str, str]] = []
    seen_exact_delivery: dict[tuple[object, ...], tuple[str, str]] = {}
    seen_logical_window: set[tuple[object, ...]] = set()
    seen_manifest_rel_paths: set[str] = set()
    duplicate_delivery_count = 0

    for mf in candidates:
        try:
            rel_path = mf.resolve().relative_to(resolved_data_dir).as_posix()
        except ValueError:
            rejected.append(
                {
                    "path": mf.name,
                    "error_type": "PathTraversalError",
                    "reason": "Manifest symlink or path escapes configured data_dir.",
                }
            )
            continue
        seen_manifest_rel_paths.add(rel_path)

        if (
            scope == MANIFEST_SCOPE_BACKFILL_REFERENCED
            and referenced_set is not None
            and rel_path not in referenced_set
        ):
            sidecar_exists = mf.with_suffix(mf.suffix + ".sha256").is_file()
            unreferenced_excluded.append(
                {
                    "path": rel_path,
                    "has_sidecar": sidecar_exists,
                    "reason": "UNREFERENCED_BY_BACKFILL_STATE",
                }
            )
            continue

        try:
            ref = load_phase1_manifest(
                mf,
                data_dir=data_dir,
                allow_unsigned_manifest=(trust_policy == MANIFEST_POLICY_ALLOW_UNSIGNED),
                instruments=instruments,
                expected_bod_master_sha256=expected_bod_master_sha256,
                bod_master_raw_path=bod_master_raw_path,
            )
            raw_bytes = resolve_and_verify_raw_artifact(ref, data_dir=data_dir)
            decoded = json.loads(raw_bytes.decode("utf-8"))
            if not isinstance(decoded, Mapping):
                raise RawArtifactVerificationError("Raw artifact JSON root must be an object.")
            data_obj = decoded.get("data")
            candles_obj = data_obj.get("candles") if isinstance(data_obj, Mapping) else None
            if not isinstance(candles_obj, list):
                raise RawArtifactVerificationError("Raw artifact missing data.candles array.")
            if len(candles_obj) != ref.record_count:
                raise RawArtifactVerificationError(
                    f"Raw artifact candle count ({len(candles_obj)}) does not match manifest "
                    f"record_count ({ref.record_count})."
                )
            exact_key = (
                ref.provider,
                ref.instrument_key,
                ref.interval,
                ref.from_date,
                ref.to_date,
                ref.retrieved_at_utc,
            )
            if exact_key in seen_exact_delivery:
                raise RawArtifactVerificationError(
                    "Duplicate manifest delivery with identical instrument/window/retrieved_at_utc."
                )
            seen_exact_delivery[exact_key] = (ref.manifest_semantic_sha256, ref.raw_sha256)

            logical_key = (
                ref.provider,
                ref.instrument_key,
                ref.interval,
                ref.from_date,
                ref.to_date,
            )
            if logical_key in seen_logical_window:
                duplicate_delivery_count += 1
            seen_logical_window.add(logical_key)

            accepted.append(ref)
            if ref.integrity_status == MANIFEST_TRUST_UNSIGNED_LEGACY:
                unsigned_legacy_paths.append(rel_path)
            else:
                tamper_evident_paths.append(rel_path)
        except (
            RawArtifactVerificationError,
            OSError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            ValueError,
            KeyError,
            TypeError,
        ) as exc:
            rejected.append(
                {
                    "path": rel_path,
                    "error_type": type(exc).__name__,
                    "reason": str(exc),
                }
            )

    if scope == MANIFEST_SCOPE_BACKFILL_REFERENCED and referenced_set is not None:
        for missing_ref in sorted(referenced_set - seen_manifest_rel_paths):
            rejected.append(
                {
                    "path": missing_ref,
                    "error_type": "MissingReferencedManifest",
                    "reason": "Backfill state references a manifest file not present on disk.",
                }
            )

    result = ManifestAuditResult(
        trust_policy=trust_policy,
        scope=scope,
        candidates_total=len(candidates),
        accepted=tuple(accepted),
        accepted_tamper_evident_paths=tuple(sorted(tamper_evident_paths)),
        accepted_unsigned_legacy_paths=tuple(sorted(unsigned_legacy_paths)),
        duplicate_delivery_count=duplicate_delivery_count,
        unreferenced_excluded=tuple(unreferenced_excluded),
        rejected=tuple(rejected),
    )
    if result.rejected:
        sample = "; ".join(f"{r['path']}: {r['reason']}" for r in result.rejected[:5])
        raise ManifestAuditError(
            f"Manifest audit rejected {len(result.rejected)} candidate(s): {sample}",
            audit_result=result,
        )
    return result


def _canonical_json_sha256(payload: object) -> str:
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class DatasetSnapshot:
    """Immutable snapshot index binding cohort, raw/canonical digests, and gate status."""

    snapshot_id: str
    snapshot_digest: str
    payload: Mapping[str, object]

    def to_dict(self) -> dict[str, object]:
        """Return a deterministic JSON-compatible dictionary."""
        return dict(self.payload)


def build_dataset_snapshot(
    *,
    provider: str,
    endpoint_identifier: str,
    interval: str,
    requested_from_date: str,
    requested_to_date: str,
    cohort: Sequence[Mapping[str, str]],
    raw_artifact_sha256s: Sequence[str],
    manifest_semantic_sha256s: Sequence[str],
    candles: Sequence[CanonicalCandle],
    observations: Sequence[CanonicalObservationRecord] = (),
    revisions: Sequence[ObservationRevisionRecord] = (),
    corporate_actions: Sequence[CorporateActionEvent] = (),
    corporate_action_register: CorporateActionRegister | None = None,
    provider_price_basis_status: str = "UNCONFIRMED",
    calendar_snapshots: Sequence[TradingCalendarSnapshot] = (),
    composite_calendar: CompositeCalendarResolver | None = None,
    lifecycles: Sequence[InstrumentLifecycle] = (),
    tick_size_unit_status: str = "unconfirmed",
    tick_size_evidence_ref: str | None = None,
    normalization_version: str = DEFAULT_NORMALIZATION_VERSION,
    canonical_schema_version: str = CANONICAL_SCHEMA_VERSION,
    feature_config: FeatureConfig | None = None,
    source_commit_sha: str | None = None,
    backfill_chunks: Sequence[BackfillChunkRecord] = (),
    completeness_reports: Sequence[CompletenessReport] = (),
    universe_policy: str = UNIVERSE_POLICY_FIXED_SAMPLE,
    integrity_status: str = MANIFEST_TRUST_TAMPER_EVIDENT,
    manifest_inventory: Mapping[str, object] | None = None,
    bod_master_sha256: str | None = None,
    bod_master_path: str | None = None,
) -> DatasetSnapshot:
    """Compute a deterministic snapshot ID and SHA-256 digest over all semantic inputs.

    Autoincrement SQLite row IDs and operational ``ingested_at_utc`` timestamps are
    intentionally excluded so replaying identical inputs in any file order yields the
    exact same ``snapshot_id`` and ``snapshot_digest``.
    """
    cfg = feature_config if feature_config is not None else FeatureConfig()
    sorted_cohort = sorted(
        (dict(item) for item in cohort),
        key=lambda item: item.get("instrument_key", ""),
    )
    sorted_raw_shas = sorted({s.lower() for s in raw_artifact_sha256s})
    sorted_manifest_shas = sorted({s.lower() for s in manifest_semantic_sha256s})

    canonical_rows = sorted(
        (
            {
                "bar_end_utc": c.bar_end_utc,
                "bar_start_utc": c.bar_start_utc,
                # Current BOD CAS eligibility is retrieval-time metadata; the raw
                # manifests and observation provenance retain it without making the
                # selected canonical row depend on delivery order.
                "close": format(float(c.close), ".17g"),
                "corporate_action_adjustment_status": c.corporate_action_adjustment_status,
                "exchange": c.exchange,
                "exchange_local_date": c.exchange_local_date,
                "exchange_local_time": c.exchange_local_time,
                "high": format(float(c.high), ".17g"),
                "historical_cas_eligibility_status": c.historical_cas_eligibility_status,
                "instrument_key": c.instrument_key,
                "interval": c.interval,
                "low": format(float(c.low), ".17g"),
                "normalization_version": c.normalization_version,
                "open": format(float(c.open), ".17g"),
                "open_interest": c.open_interest,
                "provider": c.provider,
                # Exclude delivery-offset flag so UTC/IST equivalent inputs hash identically.
                "quality_flags": list(
                    sorted(f for f in set(c.quality_flags) if f != "NON_EXCHANGE_SOURCE_OFFSET")
                ),
                "schema_version": c.schema_version,
                "segment": c.segment,
                "session_class": c.session_class,
                "session_classification_version": c.session_classification_version,
                "session_schedule_id": c.session_schedule_id,
                "volume": c.volume,
            }
            for c in candles
        ),
        key=lambda r: (
            str(r["provider"]),
            str(r["instrument_key"]),
            str(r["interval"]),
            str(r["bar_start_utc"]),
            str(r["corporate_action_adjustment_status"]),
            str(r["normalization_version"]),
        ),
    )
    obs_rows = sorted(
        (
            {
                "from_date": o.from_date,
                "manifest_file_path": o.manifest_file_path,
                "original_source_timestamp": o.original_source_timestamp,
                "provider": o.provider,
                "raw_file_path": o.raw_file_path,
                "retrieved_at_utc": o.retrieved_at_utc,
                "source_raw_sha256": o.source_raw_sha256,
                "source_record_index": o.source_record_index,
            }
            for o in observations
        ),
        key=lambda r: (
            str(r["provider"]),
            str(r["source_raw_sha256"]),
            int(str(r["source_record_index"])),
            str(r["retrieved_at_utc"]),
        ),
    )
    rev_rows = sorted(
        (
            {
                "bar_start_utc": r.bar_start_utc,
                "changed_fields": list(r.changed_fields),
                "classification": r.classification,
                "incoming_source_raw_sha256": r.incoming_source_raw_sha256,
                "incoming_source_record_index": r.incoming_source_record_index,
                "instrument_key": r.instrument_key,
                "interval": r.interval,
                "normalization_version": r.normalization_version,
                "prior_source_raw_sha256": r.prior_source_raw_sha256,
                "prior_source_record_index": r.prior_source_record_index,
                "provider": r.provider,
            }
            for r in revisions
        ),
        key=lambda r: (
            str(r["instrument_key"]),
            str(r["bar_start_utc"]),
            str(r["incoming_source_raw_sha256"]),
            int(str(r["incoming_source_record_index"])),
        ),
    )
    price_basis = resolve_price_basis(provider_price_basis_status)
    effective_corporate_actions: Sequence[CorporateActionEvent] = corporate_actions
    if corporate_action_register is not None:
        if corporate_actions and tuple(corporate_actions) != corporate_action_register.events:
            raise ValueError(
                "Conflicting corporate_actions and corporate_action_register supplied."
            )
        effective_corporate_actions = corporate_action_register.events
    ca_rows = sorted(
        (ev.to_dict() for ev in effective_corporate_actions),
        key=lambda item: (str(item["instrument_key"]), str(item["event_id"])),
    )
    active_cal_snaps = (
        composite_calendar.active_snapshots
        if composite_calendar is not None
        else calendar_snapshots
    )
    cal_rows = sorted(
        (
            {
                "calendar_complete": snap.calendar_complete,
                "calendar_version": snap.calendar_version,
                "coverage_end": snap.coverage_end.isoformat(),
                "coverage_start": snap.coverage_start.isoformat(),
                "pending_dates": sorted(d.isoformat() for d in snap.pending_dates),
                "snapshot_id": snap.snapshot_id,
                "source_sha256s": sorted({s.sha256 for s in snap.sources if s.sha256}),
                "supersedes_version": snap.supersedes_version,
            }
            for snap in active_cal_snaps
        ),
        key=lambda item: str(item["snapshot_id"]),
    )
    lc_rows = sorted(
        (lc.to_dict() for lc in lifecycles),
        key=lambda item: str(item["instrument_key"]),
    )
    chunk_status_counts: dict[str, int] = {}
    for ch in backfill_chunks:
        chunk_status_counts[ch.status] = chunk_status_counts.get(ch.status, 0) + 1
    chunk_summary = {
        "total_chunks": len(backfill_chunks),
        "status_counts": dict(sorted(chunk_status_counts.items())),
        "chunks_digest_sha256": _canonical_json_sha256(
            sorted(
                (
                    {
                        "from_date": ch.from_date,
                        "instrument_key": ch.instrument_key,
                        "interval": ch.interval,
                        "last_raw_sha256": ch.last_raw_sha256,
                        "status": ch.status,
                        "to_date": ch.to_date,
                    }
                    for ch in backfill_chunks
                ),
                key=lambda item: (
                    str(item["instrument_key"]),
                    str(item["from_date"]),
                    str(item["to_date"]),
                ),
            )
        ),
    }

    report_summaries = sorted(
        (
            {
                "acquisition_failure_count": rep.acquisition_failure_count,
                "blocking_reasons": list(rep.blocking_reasons),
                "expected_bar_count": rep.expected_bar_count,
                "final_status": rep.final_status,
                "instrument_key": rep.instrument_key,
                "missing_expected_bar_count": rep.missing_expected_bar_count,
                "observed_valid_bar_count": rep.observed_valid_bar_count,
                "quarantined_record_count": rep.quarantined_record_count,
                "trading_symbol": rep.trading_symbol,
                "unassessed_date_ranges": list(rep.unassessed_date_ranges),
                "zero_volume_valid_bar_count": rep.zero_volume_valid_bar_count,
            }
            for rep in completeness_reports
        ),
        key=lambda item: str(item["instrument_key"]),
    )

    blocking_reasons: list[str] = []
    req_from = date.fromisoformat(requested_from_date)
    req_to = date.fromisoformat(requested_to_date)
    if price_basis == PriceBasis.UNCONFIRMED or (
        corporate_action_register is not None
        and corporate_action_register.provider_policy_status == PriceBasis.UNCONFIRMED
    ):
        blocking_reasons.append("PROVIDER_PRICE_BASIS_UNCONFIRMED")
    if corporate_action_register is None:
        if not ca_rows:
            blocking_reasons.append("CORPORATE_ACTION_REGISTER_MISSING")
    elif not corporate_action_register.coverage_covers(req_from, req_to):
        blocking_reasons.append("CORPORATE_ACTION_COVERAGE_INCOMPLETE")
    if tick_size_unit_status != "verified":
        blocking_reasons.append("TICK_SIZE_UNIT_UNCONFIRMED")
    calendar_blocking_detail: str | None = None
    if composite_calendar is not None:
        cal_ok, cal_reason = composite_calendar.is_complete_for_range(req_from, req_to)
        if not cal_ok:
            blocking_reasons.append("CALENDAR_INCOMPLETE")
            calendar_blocking_detail = cal_reason
    elif not cal_rows:
        blocking_reasons.append("CALENDAR_SNAPSHOT_MISSING")
    elif any(not bool(item["calendar_complete"]) for item in cal_rows):
        blocking_reasons.append("CALENDAR_INCOMPLETE")
    if not lc_rows or len(lc_rows) < len(sorted_cohort):
        blocking_reasons.append("LIFECYCLE_EVIDENCE_INCOMPLETE")
    elif any(not lc.has_verified_provenance for lc in lifecycles):
        blocking_reasons.append("LIFECYCLE_UNVERIFIED")
    if canonical_rows and (not sorted_raw_shas or not sorted_manifest_shas):
        blocking_reasons.append("RAW_OR_MANIFEST_LINEAGE_MISSING")
    if manifest_inventory is not None:
        inv_rejected = manifest_inventory.get("rejected_count", 0)
        if isinstance(inv_rejected, int) and inv_rejected > 0:
            blocking_reasons.append(f"MANIFEST_AUDIT_FAILURES({inv_rejected})")
        inv_unsigned = manifest_inventory.get("accepted_unsigned_legacy_count", 0)
        if isinstance(inv_unsigned, int) and inv_unsigned > 0:
            blocking_reasons.append(f"UNSIGNED_LEGACY_MANIFESTS_PRESENT({inv_unsigned})")
        inv_status = manifest_inventory.get("integrity_status")
        if isinstance(inv_status, str) and inv_status:
            integrity_status = inv_status
    if not report_summaries:
        blocking_reasons.append("COMPLETENESS_REPORTS_MISSING")
    else:
        for rep in completeness_reports:
            if rep.final_status != "COMPLETE":
                blocking_reasons.append(
                    f"INSTRUMENT_NOT_COMPLETE:{rep.instrument_key}:{rep.final_status}"
                )
    # Old PR #8 replay runs recorded current-BOD CAS eligibility changes as
    # observation revisions. Preserve and hash every revision, but do not treat
    # this retrieval-time metadata as a changed market observation. Any other
    # changed canonical field remains a blocking revision requiring adjudication.
    metadata_only_revision_count = sum(
        1 for revision in revisions if set(revision.changed_fields) == {"cas_eligible_status"}
    )
    material_revision_count = len(revisions) - metadata_only_revision_count
    if material_revision_count:
        blocking_reasons.append(f"OBSERVATION_REVISIONS_REQUIRE_REVIEW({material_revision_count})")
    if any(
        ch.status in {"FAILED_RETRYABLE", "FAILED_PERMANENT", "PENDING"} for ch in backfill_chunks
    ):
        blocking_reasons.append("BACKFILL_CHUNKS_NON_TERMINAL_OR_FAILED")

    final_gate_status = "PASS" if not blocking_reasons else "BLOCKED"
    semantic_body: dict[str, object] = {
        "backfill_summary": chunk_summary,
        "bod_master_path": bod_master_path,
        "bod_master_sha256": bod_master_sha256,
        "calendar_blocking_detail": calendar_blocking_detail,
        "calendar_snapshots": cal_rows,
        "canonical_candles_count": len(canonical_rows),
        "canonical_content_sha256": _canonical_json_sha256(canonical_rows),
        "canonical_observations_count": len(obs_rows),
        "canonical_observations_sha256": _canonical_json_sha256(obs_rows),
        "canonical_schema_version": canonical_schema_version,
        "cohort": sorted_cohort,
        "composite_calendar_summary": (
            composite_calendar.to_dict() if composite_calendar is not None else None
        ),
        "corporate_action_coverage": (
            corporate_action_register.to_coverage_dict()
            if corporate_action_register is not None
            else None
        ),
        "corporate_action_register_sha256": _canonical_json_sha256(ca_rows),
        "corporate_actions_count": len(ca_rows),
        "endpoint_identifier": endpoint_identifier,
        "feature_config_hash": cfg.config_hash,
        "feature_engine_version": FEATURE_ENGINE_VERSION,
        "feature_schema_version": FEATURE_SCHEMA_VERSION,
        "final_gate_status": final_gate_status,
        "integrity_status": integrity_status,
        "interval": interval,
        "lifecycle_evidence_sha256": _canonical_json_sha256(lc_rows),
        "lifecycle_records_count": len(lc_rows),
        "lifecycle_verified_count": sum(1 for lc in lifecycles if lc.has_verified_provenance),
        "manifest_inventory": dict(manifest_inventory) if manifest_inventory is not None else None,
        "manifest_semantic_sha256s": sorted_manifest_shas,
        "normalization_version": normalization_version,
        "observation_material_revisions_count": material_revision_count,
        "observation_metadata_revisions_count": metadata_only_revision_count,
        "observation_revisions_count": len(rev_rows),
        "observation_revisions_sha256": _canonical_json_sha256(rev_rows),
        "per_instrument_completeness": report_summaries,
        "provider": provider,
        "provider_price_basis_status": price_basis.value,
        "raw_artifact_sha256s": sorted_raw_shas,
        "requested_from_date": requested_from_date,
        "requested_to_date": requested_to_date,
        "snapshot_blocking_reasons": sorted(dict.fromkeys(blocking_reasons)),
        "snapshot_schema_version": DATASET_SNAPSHOT_SCHEMA_VERSION,
        "source_commit_sha": source_commit_sha,
        "superseded_calendar_versions": (
            list(composite_calendar.superseded_versions) if composite_calendar is not None else []
        ),
        "tick_size_evidence_ref": tick_size_evidence_ref,
        "tick_size_unit_status": tick_size_unit_status,
        "universe_policy": universe_policy,
    }
    digest = _canonical_json_sha256(semantic_body)
    snapshot_id = f"snap_{digest[:16]}"
    payload = {
        **semantic_body,
        "snapshot_digest": digest,
        "snapshot_id": snapshot_id,
    }
    return DatasetSnapshot(
        snapshot_id=snapshot_id,
        snapshot_digest=digest,
        payload=payload,
    )


def write_dataset_snapshot(snapshot: DatasetSnapshot, output_path: Path) -> Path:
    """Write immutable dataset snapshot manifest + detached SHA-256 sidecar."""
    return write_manifest_artifact(output_path, snapshot.to_dict())
