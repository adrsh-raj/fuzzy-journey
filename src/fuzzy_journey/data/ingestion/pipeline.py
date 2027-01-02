"""Raw data persistence, SHA256 manifests, and controlled Phase 1 acquisition."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fuzzy_journey.data.models import (
    InstrumentRecord,
    ManifestRecord,
    ProviderMetadata,
)
from fuzzy_journey.data.providers.base import MarketDataProvider
from fuzzy_journey.data.validation.candles import (
    ExchangeCalendar,
    ValidationReport,
    validate_candles,
)

MANIFEST_SCHEMA_VERSION = "1.0"
_SAFE_SLUG_PATTERN = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_slug(value: str) -> str:
    return _SAFE_SLUG_PATTERN.sub("_", value.strip()).strip("_") or "item"


def compute_sha256(data: bytes) -> str:
    """Compute lowercase hexadecimal SHA256 digest of ``data``."""
    return hashlib.sha256(data).hexdigest()


def _write_once_atomically(output_path: Path, encoded: bytes) -> None:
    """Create an artifact atomically without ever replacing existing evidence."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.exists():
        if output_path.read_bytes() == encoded:
            return
        raise FileExistsError(
            f"Refusing to overwrite immutable artifact {output_path.name}; "
            "use a new content-addressed or run-specific filename."
        )

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{output_path.name}.", suffix=".tmp", dir=output_path.parent
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp_path, output_path)
        except FileExistsError:
            if output_path.read_bytes() != encoded:
                raise FileExistsError(
                    f"Refusing to overwrite immutable artifact {output_path.name}."
                ) from None
        dir_fd = os.open(output_path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        tmp_path.unlink(missing_ok=True)


def _exchange_date_from_utc(raw_timestamp: str) -> date:
    normalized = raw_timestamp.strip().replace("Z", "+00:00")
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("Provider retrieval timestamp must be timezone-aware.")
    return parsed.astimezone(ZoneInfo("Asia/Kolkata")).date()


def save_raw_bytes(output_path: Path, raw_bytes: bytes) -> str:
    """Persist immutable raw provider bytes (WORM) and return their SHA256 digest."""
    checksum = compute_sha256(raw_bytes)
    _write_once_atomically(output_path, raw_bytes)
    return checksum


def _content_addressed_path(output_path: Path, encoded: bytes) -> Path:
    """Keep colliding immutable artifacts by assigning a SHA-256-suffixed path."""
    if not output_path.exists() or output_path.read_bytes() == encoded:
        return output_path
    digest = compute_sha256(encoded)
    candidate = output_path.with_name(f"{output_path.stem}_{digest[:16]}{output_path.suffix}")
    if candidate.exists() and candidate.read_bytes() != encoded:
        raise FileExistsError(f"Content-addressed artifact collision at {candidate.name}.")
    return candidate


def write_json_artifact(output_path: Path, payload: Mapping[str, object]) -> Path:
    """Atomically persist deterministic UTF-8 JSON without overwriting existing evidence."""
    encoded = (json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n").encode(
        "utf-8"
    )
    resolved_path = _content_addressed_path(output_path, encoded)
    _write_once_atomically(resolved_path, encoded)
    return resolved_path


def write_manifest_artifact(output_path: Path, payload: Mapping[str, object]) -> Path:
    """Write a manifest plus detached checksum for accidental-tamper detection.

    A detached checksum is not a signature: independently pin or back up the sidecar
    to detect an actor who can edit both the manifest and its sidecar.
    """
    manifest_path = write_json_artifact(output_path, payload)
    digest = compute_sha256(manifest_path.read_bytes())
    _write_once_atomically(
        manifest_path.with_suffix(manifest_path.suffix + ".sha256"),
        (digest + "\n").encode("ascii"),
    )
    return manifest_path


def build_manifest(
    *,
    metadata: ProviderMetadata,
    endpoint_identifier: str,
    retrieved_at_utc: str,
    record_count: int,
    sha256: str,
    raw_file_path: str,
    provenance: str,
    instrument_key: str | None = None,
    symbol: str | None = None,
    interval: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    schema_version: str = MANIFEST_SCHEMA_VERSION,
    session_classification_version: str | None = None,
    session_schedule_ids: Sequence[str] = (),
    session_schedule_sources: Sequence[str] = (),
    cas_eligible_at_retrieval: bool | None = None,
    cas_eligible_status: str | None = None,
    cas_eligible_as_of_date: str | None = None,
    historical_cas_eligibility_status: str | None = None,
    source_commit_sha: str | None = None,
) -> ManifestRecord:
    """Construct a reproducible provenance manifest containing zero credentials."""
    return ManifestRecord(
        provider=metadata.provider,
        api_version=metadata.api_version,
        endpoint_identifier=endpoint_identifier,
        instrument_key=instrument_key,
        symbol=symbol,
        interval=interval,
        from_date=from_date,
        to_date=to_date,
        retrieved_at_utc=retrieved_at_utc,
        exchange_timezone=metadata.exchange_timezone,
        record_count=record_count,
        sha256=sha256,
        schema_version=schema_version,
        corporate_action_adjustment_status=metadata.corporate_action_adjustment_status,
        provenance=provenance,
        raw_file_path=raw_file_path,
        session_classification_version=session_classification_version,
        session_schedule_ids=tuple(session_schedule_ids),
        session_schedule_sources=tuple(session_schedule_sources),
        cas_eligible_at_retrieval=cas_eligible_at_retrieval,
        cas_eligible_status=cas_eligible_status,
        cas_eligible_as_of_date=cas_eligible_as_of_date,
        historical_cas_eligibility_status=historical_cas_eligibility_status,
        source_commit_sha=source_commit_sha,
    )


@dataclass(frozen=True)
class InstrumentIngestionResult:
    """Result summary for an instrument-master fetch and local persistence run."""

    instruments: tuple[InstrumentRecord, ...]
    total_raw_records: int
    http_status: int
    raw_path: Path
    manifest_path: Path
    manifest: ManifestRecord


@dataclass(frozen=True)
class SampleHistoryIngestionResult:
    """Result summary for a historical sample fetch, validation, and persistence run."""

    http_status: int
    raw_path: Path
    manifest_path: Path
    validation_report_path: Path
    manifest: ManifestRecord
    validation_report: ValidationReport


def fetch_and_persist_instruments(
    provider: MarketDataProvider,
    *,
    output_dir: Path,
    source_commit_sha: str | None = None,
) -> InstrumentIngestionResult:
    """Fetch public BOD instrument master, save raw bytes verbatim, and write manifest."""
    result = provider.get_instruments()
    metadata = provider.get_provider_metadata()
    stamp = _exchange_date_from_utc(result.downloaded_at_utc).isoformat()
    raw_rel = Path("raw") / metadata.provider / "instruments" / f"NSE_{stamp}.json.gz"
    raw_path = _content_addressed_path(output_dir / raw_rel, result.raw_body)
    raw_rel = raw_path.relative_to(output_dir)
    checksum = save_raw_bytes(raw_path, result.raw_body)

    manifest = build_manifest(
        metadata=metadata,
        endpoint_identifier=metadata.instruments_url,
        retrieved_at_utc=result.downloaded_at_utc,
        record_count=len(result.instruments),
        sha256=checksum,
        raw_file_path=str(raw_rel),
        provenance=(
            f"Official {metadata.provider} BOD NSE instrument JSON "
            f"(filtered NSE_EQ/EQ/NSE from {result.total_raw_records} total records)"
        ),
        source_commit_sha=source_commit_sha,
    )
    manifest_path = output_dir / "manifests" / f"instruments_{metadata.provider}_{stamp}.json"
    manifest_path = write_manifest_artifact(manifest_path, manifest.to_dict())
    return InstrumentIngestionResult(
        instruments=result.instruments,
        total_raw_records=result.total_raw_records,
        http_status=result.http_status,
        raw_path=raw_path,
        manifest_path=manifest_path,
        manifest=manifest,
    )


def _parse_optional_iso_date(raw: str | None) -> date | None:
    if raw is None or len(raw) < 10:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def fetch_and_persist_sample_history(
    provider: MarketDataProvider,
    *,
    instrument_key: str,
    symbol: str | None,
    interval: str,
    from_date: date,
    to_date: date,
    output_dir: Path,
    holidays: frozenset[date] = frozenset(),
    calendar: ExchangeCalendar | None = None,
    instruments: Sequence[InstrumentRecord] | None = None,
    cas_eligible: bool | None = None,
    cas_eligible_status: str | None = None,
    cas_eligible_as_of_date: date | None = None,
    historical_cas_eligibility_confirmed: bool = False,
    source_commit_sha: str | None = None,
) -> SampleHistoryIngestionResult:
    """Fetch a bounded historical sample, persist raw JSON verbatim, validate, and manifest.

    If the provider returns candles in strict descending order (newest-first),
    raw bytes remain untouched on disk and a chronologically sorted copy is
    validated with ``received_order='descending'`` and
    ``sorted_for_validation=True`` explicitly recorded in the validation report.
    Empty responses are preserved verbatim for audit and fail validation with
    ``NO_DATA``.
    """
    result = provider.get_historical_candles(
        instrument_key=instrument_key,
        interval=interval,
        from_date=from_date,
        to_date=to_date,
        instruments=instruments,
    )
    if not isinstance(historical_cas_eligibility_confirmed, bool):
        raise ValueError("historical_cas_eligibility_confirmed must be an actual bool.")
    if not isinstance(result.retrieved_at_utc, str) or not result.retrieved_at_utc.strip():
        raise ValueError("Provider retrieved_at_utc watermark must be a non-empty ISO string.")
    try:
        parsed_watermark = datetime.fromisoformat(
            result.retrieved_at_utc.strip().replace("Z", "+00:00")
        )
    except ValueError as exc:
        raise ValueError("Provider retrieved_at_utc watermark is invalid ISO 8601.") from exc
    if parsed_watermark.tzinfo is None or parsed_watermark.utcoffset() is None:
        raise ValueError("Provider retrieved_at_utc watermark must include a timezone offset.")
    for candle_index, candle in enumerate(result.candles):
        timestamp = candle.timestamp
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise ValueError(
                f"Provider candle {candle_index} timestamp must include a timezone offset."
            )
    eff_cas_eligible = cas_eligible
    eff_cas_status = cas_eligible_status
    eff_cas_as_of = cas_eligible_as_of_date
    if instruments is not None and eff_cas_eligible is None and eff_cas_status is None:
        matched = next(
            (rec for rec in instruments if rec.instrument_key.strip() == result.instrument_key),
            None,
        )
        if matched is not None:
            eff_cas_eligible = matched.cas_eligible
            eff_cas_status = matched.cas_eligible_status
            if eff_cas_as_of is None:
                try:
                    eff_cas_as_of = _exchange_date_from_utc(matched.downloaded_at)
                except ValueError as exc:
                    raise ValueError(
                        "Instrument master downloaded_at must be timezone-aware."
                    ) from exc

    metadata = provider.get_provider_metadata()
    safe_key = _safe_slug(result.instrument_key)
    filename = f"{safe_key}_{interval}_{from_date.isoformat()}_{to_date.isoformat()}.json"
    raw_rel = Path("raw") / metadata.provider / "historical" / filename
    raw_path = _content_addressed_path(output_dir / raw_rel, result.raw_body)
    raw_rel = raw_path.relative_to(output_dir)
    checksum = save_raw_bytes(raw_path, result.raw_body)

    raw_report = validate_candles(
        result.candles,
        expected_timezone=metadata.exchange_timezone,
        holidays=holidays,
        calendar=calendar,
        from_date=from_date,
        to_date=to_date,
        require_chronological=False,
        cas_eligible=eff_cas_eligible,
        cas_eligible_status=eff_cas_status,
        cas_eligible_as_of_date=eff_cas_as_of,
        historical_cas_eligibility_confirmed=historical_cas_eligibility_confirmed,
    )
    if raw_report.received_order == "descending":
        ordered_candles = sorted(result.candles, key=lambda candle: candle.timestamp)
        validation_report = validate_candles(
            ordered_candles,
            expected_timezone=metadata.exchange_timezone,
            holidays=holidays,
            calendar=calendar,
            from_date=from_date,
            to_date=to_date,
            require_chronological=True,
            sorted_for_validation=True,
            cas_eligible=eff_cas_eligible,
            cas_eligible_status=eff_cas_status,
            cas_eligible_as_of_date=eff_cas_as_of,
            historical_cas_eligibility_confirmed=historical_cas_eligibility_confirmed,
        )
        # Preserve observed raw order explicitly alongside post-sort check.
        validation_report = replace(
            validation_report,
            received_order="descending",
            received_chronological=False,
            sorted_for_validation=True,
        )
    else:
        validation_report = validate_candles(
            result.candles,
            expected_timezone=metadata.exchange_timezone,
            holidays=holidays,
            calendar=calendar,
            from_date=from_date,
            to_date=to_date,
            require_chronological=True,
            sorted_for_validation=False,
            cas_eligible=eff_cas_eligible,
            cas_eligible_status=eff_cas_status,
            cas_eligible_as_of_date=eff_cas_as_of,
            historical_cas_eligibility_confirmed=historical_cas_eligibility_confirmed,
        )

    base_name = (
        f"historical_{metadata.provider}_{safe_key}_{interval}_"
        f"{from_date.isoformat()}_{to_date.isoformat()}"
    )
    manifest_path = output_dir / "manifests" / f"{base_name}.json"
    validation_path = output_dir / "manifests" / f"{base_name}.validation.json"

    manifest = build_manifest(
        metadata=metadata,
        endpoint_identifier=result.endpoint_identifier,
        retrieved_at_utc=result.retrieved_at_utc,
        record_count=len(result.candles),
        sha256=checksum,
        raw_file_path=str(raw_rel),
        provenance=(
            f"Upstox {metadata.api_version} historical candle fetch; "
            f"private research use only (no redistribution)."
        ),
        instrument_key=result.instrument_key,
        symbol=symbol,
        interval=interval,
        from_date=from_date.isoformat(),
        to_date=to_date.isoformat(),
        session_classification_version=validation_report.session_classification_version,
        session_schedule_ids=validation_report.session_schedule_ids,
        session_schedule_sources=validation_report.session_schedule_sources,
        cas_eligible_at_retrieval=validation_report.cas_eligible,
        cas_eligible_status=validation_report.cas_eligible_status,
        cas_eligible_as_of_date=validation_report.cas_eligible_as_of_date,
        historical_cas_eligibility_status=validation_report.historical_cas_eligibility_status,
        source_commit_sha=source_commit_sha,
    )
    manifest_path = write_manifest_artifact(manifest_path, manifest.to_dict())
    validation_path = write_json_artifact(validation_path, validation_report.to_dict())
    return SampleHistoryIngestionResult(
        http_status=result.http_status,
        raw_path=raw_path,
        manifest_path=manifest_path,
        validation_report_path=validation_path,
        manifest=manifest,
        validation_report=validation_report,
    )
