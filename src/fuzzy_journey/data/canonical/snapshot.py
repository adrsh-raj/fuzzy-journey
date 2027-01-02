"""Deterministic, hash-addressable dataset snapshot manifest/index (Phase 3.5)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from fuzzy_journey.data.canonical.models import (
    CANONICAL_SCHEMA_VERSION,
    DEFAULT_NORMALIZATION_VERSION,
    MANIFEST_TRUST_TAMPER_EVIDENT,
    CanonicalCandle,
    CanonicalObservationRecord,
    ObservationRevisionRecord,
)
from fuzzy_journey.data.corporate_actions.models import CorporateActionEvent
from fuzzy_journey.data.ingestion.backfill import BackfillChunkRecord
from fuzzy_journey.data.ingestion.pipeline import write_manifest_artifact
from fuzzy_journey.data.models import InstrumentLifecycle
from fuzzy_journey.data.validation.calendar import TradingCalendarSnapshot
from fuzzy_journey.data.validation.completeness import CompletenessReport
from fuzzy_journey.features.config import (
    FEATURE_ENGINE_VERSION,
    FEATURE_SCHEMA_VERSION,
    FeatureConfig,
)

DATASET_SNAPSHOT_SCHEMA_VERSION = "1.0"
UNIVERSE_POLICY_FIXED_SAMPLE = "fixed_engineering_sample_not_survivorship_free"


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
    provider_price_basis_status: str = "UNCONFIRMED",
    calendar_snapshots: Sequence[TradingCalendarSnapshot] = (),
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
    ca_rows = sorted(
        (ev.to_dict() for ev in corporate_actions),
        key=lambda item: (str(item["instrument_key"]), str(item["event_id"])),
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
            }
            for snap in calendar_snapshots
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
    if provider_price_basis_status.upper() == "UNCONFIRMED":
        blocking_reasons.append("PROVIDER_PRICE_BASIS_UNCONFIRMED")
    if tick_size_unit_status != "verified":
        blocking_reasons.append("TICK_SIZE_UNIT_UNCONFIRMED")
    if not cal_rows:
        blocking_reasons.append("CALENDAR_SNAPSHOT_MISSING")
    elif any(not bool(item["calendar_complete"]) for item in cal_rows):
        blocking_reasons.append("CALENDAR_INCOMPLETE")
    if not lc_rows or len(lc_rows) < len(sorted_cohort):
        blocking_reasons.append("LIFECYCLE_EVIDENCE_INCOMPLETE")
    elif any(not lc.has_verified_provenance for lc in lifecycles):
        blocking_reasons.append("LIFECYCLE_UNVERIFIED")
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
        blocking_reasons.append(
            f"OBSERVATION_REVISIONS_REQUIRE_REVIEW({material_revision_count})"
        )
    if any(
        ch.status in {"FAILED_RETRYABLE", "FAILED_PERMANENT", "PENDING"} for ch in backfill_chunks
    ):
        blocking_reasons.append("BACKFILL_CHUNKS_NON_TERMINAL_OR_FAILED")

    final_gate_status = "PASS" if not blocking_reasons else "BLOCKED"
    semantic_body: dict[str, object] = {
        "backfill_summary": chunk_summary,
        "calendar_snapshots": cal_rows,
        "canonical_candles_count": len(canonical_rows),
        "canonical_content_sha256": _canonical_json_sha256(canonical_rows),
        "canonical_observations_count": len(obs_rows),
        "canonical_observations_sha256": _canonical_json_sha256(obs_rows),
        "canonical_schema_version": canonical_schema_version,
        "cohort": sorted_cohort,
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
        "manifest_semantic_sha256s": sorted_manifest_shas,
        "normalization_version": normalization_version,
        "observation_revisions_count": len(rev_rows),
        "observation_metadata_revisions_count": metadata_only_revision_count,
        "observation_material_revisions_count": material_revision_count,
        "observation_revisions_sha256": _canonical_json_sha256(rev_rows),
        "per_instrument_completeness": report_summaries,
        "provider": provider,
        "provider_price_basis_status": provider_price_basis_status,
        "raw_artifact_sha256s": sorted_raw_shas,
        "requested_from_date": requested_from_date,
        "requested_to_date": requested_to_date,
        "snapshot_blocking_reasons": sorted(dict.fromkeys(blocking_reasons)),
        "snapshot_schema_version": DATASET_SNAPSHOT_SCHEMA_VERSION,
        "source_commit_sha": source_commit_sha,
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
