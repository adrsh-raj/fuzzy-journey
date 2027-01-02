"""Phase 2 row-level canonical normalizer consuming immutable Phase 1 raw artifacts."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fuzzy_journey.data.canonical.models import (
    CANONICAL_SCHEMA_VERSION,
    DEFAULT_NORMALIZATION_VERSION,
    DEFAULT_OUTLIER_MAX_BAR_RANGE_PCT,
    MANIFEST_DIGEST_VERSION,
    MANIFEST_TRUST_TAMPER_EVIDENT,
    MANIFEST_TRUST_UNSIGNED_LEGACY,
    CanonicalCandle,
    NormalizationBatch,
    QuarantineRecord,
    RowOutcome,
    SourceManifestRef,
    diff_canonical_fields,
)
from fuzzy_journey.data.instruments.master import (
    InstrumentResolutionError,
    resolve_instrument_by_key,
    validate_nse_eq_instrument_key_format,
)
from fuzzy_journey.data.models import InstrumentRecord
from fuzzy_journey.data.validation.candles import (
    DEFAULT_EXCHANGE_TIMEZONE,
    ExchangeCalendar,
    _date_range,
    _expected_session_slots,
    _is_expected_trading_day,
)
from fuzzy_journey.data.validation.schedules import (
    CAS_INITIAL_EFFECTIVE_DATE,
    SESSION_CLASS_CLOSING_AUCTION,
    SESSION_CLASS_CONTINUOUS,
    SESSION_CLASS_UNCLASSIFIED_EXTENDED,
    SESSION_CLASSIFICATION_VERSION,
    SessionSchedule,
    classify_bar_time,
    is_ambiguous_cas_window_time,
    resolve_session_schedule,
)

EXPECTED_INTERVAL_MINUTES = 5
_SHA256_HEX_CHARS = frozenset("0123456789abcdef")


class CanonicalPipelineError(ValueError):
    """Base error for Phase 2 canonical normalization failures."""


class RawArtifactVerificationError(CanonicalPipelineError):
    """Raised when a Phase 1 manifest or raw artifact fails integrity/safety checks."""


def _is_sha256_hex(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in _SHA256_HEX_CHARS for ch in value.lower())
    )


def _optional_iso_date(raw: str | None) -> date | None:
    if raw is None or len(raw) < 10:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def _relative_label(path: Path, *, root: Path) -> str:
    resolved_root = root.resolve()
    resolved_path = path.resolve()
    try:
        return str(resolved_path.relative_to(resolved_root))
    except ValueError:
        return path.name


_MANIFEST_SELF_HASH_KEYS = frozenset({"manifest_semantic_sha256", "manifest_sha256"})
_SUPPORTED_MANIFEST_SCHEMA_VERSIONS = frozenset({"1.0"})


def compute_manifest_semantic_digest(payload: Mapping[str, object]) -> str:
    """Compute canonical SHA-256 over all semantic manifest fields (excluding self-hashes).

    Canonical serialization: UTF-8 JSON with sorted keys, compact separators
    ``(',', ':')``, ASCII escaping, and ``allow_nan=False``. Excludes self-hash
    fields so the digest is stable and unambiguous.
    """
    normalized: dict[str, object] = {}
    for key, value in payload.items():
        if key in _MANIFEST_SELF_HASH_KEYS:
            continue
        normalized[key] = value
    encoded = json.dumps(
        normalized,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _parse_strict_utc_watermark(raw_value: object, *, label: str) -> str:
    """Parse an explicit timezone-aware timestamp and normalize to UTC ISO 8601.

    Never assumes local machine timezone for naive inputs (F6 fail-closed invariant).
    """
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise RawArtifactVerificationError(f"{label} must be a non-empty ISO 8601 string.")
    try:
        parsed = datetime.fromisoformat(raw_value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise RawArtifactVerificationError(f"{label} is invalid ISO 8601.") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise RawArtifactVerificationError(f"{label} must include a timezone offset.")
    return parsed.astimezone(UTC).isoformat()


def load_phase1_manifest(
    manifest_path: Path,
    *,
    data_dir: Path,
    allow_unsigned_manifest: bool = False,
    instruments: Sequence[InstrumentRecord] | None = None,
    expected_provider: str | None = "upstox",
    expected_bod_master_sha256: str | None = None,
    bod_master_raw_path: Path | None = None,
) -> SourceManifestRef:
    """Load and validate a Phase 1 historical manifest JSON without touching raw bytes."""
    if not manifest_path.is_file():
        raise RawArtifactVerificationError(f"Phase 1 manifest not found: {manifest_path.name}.")
    try:
        manifest_bytes = manifest_path.read_bytes()
        loaded = json.loads(manifest_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RawArtifactVerificationError(f"Malformed Phase 1 manifest JSON: {exc}") from exc

    if not isinstance(loaded, Mapping):
        raise RawArtifactVerificationError("Phase 1 manifest root must be a JSON object.")

    sidecar_path = manifest_path.with_suffix(manifest_path.suffix + ".sha256")
    if sidecar_path.is_file():
        try:
            expected_manifest_sha = sidecar_path.read_text(encoding="ascii").strip().lower()
        except (OSError, UnicodeDecodeError) as exc:
            raise RawArtifactVerificationError(
                "Unable to read Phase 1 manifest SHA256 sidecar."
            ) from exc
        actual_manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
        if not _is_sha256_hex(expected_manifest_sha) or not hmac.compare_digest(
            expected_manifest_sha, actual_manifest_sha
        ):
            raise RawArtifactVerificationError(
                "Phase 1 manifest SHA256 sidecar mismatch; manifest metadata may have changed."
            )
        integrity_status = MANIFEST_TRUST_TAMPER_EVIDENT
    elif not allow_unsigned_manifest:
        raise RawArtifactVerificationError(
            "Phase 1 manifest has no detached .sha256 integrity sidecar. "
            "For legacy artifacts, explicitly pass allow_unsigned_manifest=True after review."
        )
    else:
        integrity_status = MANIFEST_TRUST_UNSIGNED_LEGACY

    if expected_bod_master_sha256 is not None:
        if not _is_sha256_hex(expected_bod_master_sha256):
            raise RawArtifactVerificationError(
                "expected_bod_master_sha256 must be a 64-character hex digest."
            )
        if bod_master_raw_path is None or not bod_master_raw_path.is_file():
            raise RawArtifactVerificationError(
                "expected_bod_master_sha256 requires an existing bod_master_raw_path."
            )
        actual_bod_sha = hashlib.sha256(bod_master_raw_path.read_bytes()).hexdigest()
        if not hmac.compare_digest(actual_bod_sha, expected_bod_master_sha256.lower()):
            raise RawArtifactVerificationError(
                "BOD instrument master SHA256 mismatch against expected_bod_master_sha256."
            )

    provider = loaded.get("provider")
    api_version = loaded.get("api_version")
    endpoint_identifier = loaded.get("endpoint_identifier")
    instrument_key = loaded.get("instrument_key")
    interval = loaded.get("interval")
    has_exchange_tz = "exchange_timezone" in loaded
    raw_exchange_tz = loaded.get("exchange_timezone")
    record_count = loaded.get("record_count")
    raw_file_path = loaded.get("raw_file_path")
    raw_sha256 = loaded.get("sha256")
    raw_retrieved_at = loaded.get("retrieved_at_utc")
    raw_schema_version = loaded.get("schema_version")
    adj_status = loaded.get("corporate_action_adjustment_status") or "unconfirmed"
    provenance = loaded.get("provenance") or ""

    if not isinstance(provider, str) or not provider.strip():
        raise RawArtifactVerificationError("Manifest missing non-empty 'provider'.")
    clean_provider = provider.strip()
    if expected_provider is not None and clean_provider != expected_provider:
        raise RawArtifactVerificationError(
            f"Manifest provider {clean_provider!r} does not match expected {expected_provider!r}."
        )
    if not isinstance(api_version, str) or not api_version.strip():
        raise RawArtifactVerificationError("Manifest missing non-empty 'api_version'.")
    if not isinstance(endpoint_identifier, str) or not endpoint_identifier.strip():
        raise RawArtifactVerificationError("Manifest missing non-empty 'endpoint_identifier'.")
    if not isinstance(raw_schema_version, str) or raw_schema_version.strip() not in (
        _SUPPORTED_MANIFEST_SCHEMA_VERSIONS
    ):
        raise RawArtifactVerificationError(
            f"Unsupported or missing manifest 'schema_version': {raw_schema_version!r}."
        )
    schema_version = raw_schema_version.strip()
    if not isinstance(instrument_key, str) or not instrument_key.strip():
        raise RawArtifactVerificationError(
            "Manifest missing 'instrument_key' (instrument-master manifests are not historical)."
        )
    try:
        validated_key = validate_nse_eq_instrument_key_format(instrument_key)
    except InstrumentResolutionError as exc:
        raise RawArtifactVerificationError(f"Invalid manifest instrument_key: {exc}") from exc
    key_isin = validated_key.split("|", 1)[1]
    raw_isin = loaded.get("isin")
    if raw_isin is not None and (
        not isinstance(raw_isin, str) or raw_isin.strip().upper() != key_isin
    ):
        raise RawArtifactVerificationError(
            f"Manifest 'isin' ({raw_isin!r}) does not match instrument_key ISIN ({key_isin!r})."
        )

    if interval != "5m":
        raise RawArtifactVerificationError("Phase 2 supports canonical '5m' manifests only.")
    if not has_exchange_tz or not isinstance(raw_exchange_tz, str) or not raw_exchange_tz.strip():
        raise RawArtifactVerificationError(
            "Manifest missing or blank 'exchange_timezone' "
            f"(expected '{DEFAULT_EXCHANGE_TIMEZONE}')."
        )
    exchange_tz = raw_exchange_tz.strip()
    if exchange_tz != DEFAULT_EXCHANGE_TIMEZONE:
        raise RawArtifactVerificationError(
            f"Manifest 'exchange_timezone' must be exactly '{DEFAULT_EXCHANGE_TIMEZONE}' "
            f"(got '{exchange_tz}')."
        )
    if isinstance(record_count, bool) or not isinstance(record_count, int) or record_count < 0:
        raise RawArtifactVerificationError("Manifest 'record_count' must be a non-negative int.")
    if not isinstance(raw_file_path, str) or not raw_file_path.strip():
        raise RawArtifactVerificationError("Manifest missing non-empty 'raw_file_path'.")
    if Path(raw_file_path).is_absolute():
        raise RawArtifactVerificationError("Manifest 'raw_file_path' must be relative to data_dir.")
    if not isinstance(raw_sha256, str) or not _is_sha256_hex(raw_sha256):
        raise RawArtifactVerificationError("Manifest 'sha256' must be a 64-character hex digest.")
    retrieved_at_utc = _parse_strict_utc_watermark(
        raw_retrieved_at, label="Manifest 'retrieved_at_utc'"
    )

    adj_clean = str(adj_status).strip() or "unconfirmed"
    # Local import avoids package-level cycle with corporate_actions.adjustments -> pipeline.
    from fuzzy_journey.data.corporate_actions.models import (
        AdjustmentPolicyError,
        resolve_price_basis,
    )

    try:
        resolve_price_basis(adj_clean)
    except AdjustmentPolicyError as exc:
        raise RawArtifactVerificationError(
            f"Invalid manifest 'corporate_action_adjustment_status': {exc}"
        ) from exc

    raw_symbol = loaded.get("symbol")
    trading_symbol = (
        raw_symbol.strip().upper() if isinstance(raw_symbol, str) and raw_symbol.strip() else None
    )
    if instruments is not None:
        try:
            matched = resolve_instrument_by_key(validated_key, instruments)
        except InstrumentResolutionError as exc:
            raise RawArtifactVerificationError(
                f"Manifest identity cross-check failed against instrument master: {exc}"
            ) from exc
        if matched.isin.upper() != key_isin:
            raise RawArtifactVerificationError(
                f"Instrument master ISIN mismatch for {validated_key!r}."
            )
        if trading_symbol is not None and matched.trading_symbol.strip().upper() != trading_symbol:
            raise RawArtifactVerificationError(
                f"Manifest symbol {trading_symbol!r} does not match master symbol "
                f"{matched.trading_symbol!r} for {validated_key!r}."
            )

    raw_from = loaded.get("from_date")
    raw_to = loaded.get("to_date")
    from_date = raw_from.strip() if isinstance(raw_from, str) and raw_from.strip() else None
    to_date = raw_to.strip() if isinstance(raw_to, str) and raw_to.strip() else None
    parsed_from = _optional_iso_date(from_date) if from_date is not None else None
    parsed_to = _optional_iso_date(to_date) if to_date is not None else None
    if from_date is not None and parsed_from is None:
        raise RawArtifactVerificationError("Manifest 'from_date' is not a valid YYYY-MM-DD date.")
    if to_date is not None and parsed_to is None:
        raise RawArtifactVerificationError("Manifest 'to_date' is not a valid YYYY-MM-DD date.")
    if parsed_from is not None and parsed_to is not None and parsed_from > parsed_to:
        raise RawArtifactVerificationError(
            f"Manifest 'from_date' ({from_date}) exceeds 'to_date' ({to_date})."
        )

    raw_cas = loaded.get("cas_eligible_at_retrieval")
    raw_cas_status = loaded.get("cas_eligible_status")
    if isinstance(raw_cas, bool):
        cas_eligible: bool | None = raw_cas
        cas_status = (
            raw_cas_status.strip()
            if isinstance(raw_cas_status, str) and raw_cas_status.strip()
            else ("eligible" if raw_cas else "not_eligible")
        )
    elif raw_cas is None:
        cas_eligible = None
        cas_status = (
            raw_cas_status.strip()
            if isinstance(raw_cas_status, str) and raw_cas_status.strip()
            else "missing"
        )
    else:
        cas_eligible = None
        cas_status = "malformed"

    raw_as_of = loaded.get("cas_eligible_as_of_date")
    cas_as_of = raw_as_of.strip() if isinstance(raw_as_of, str) and raw_as_of.strip() else None
    if cas_as_of is not None and _optional_iso_date(cas_as_of) is None:
        raise RawArtifactVerificationError("Manifest 'cas_eligible_as_of_date' is invalid.")

    semantic_payload: dict[str, object] = {
        "api_version": api_version.strip(),
        "cas_eligible_as_of_date": cas_as_of,
        "cas_eligible_at_retrieval": cas_eligible,
        "cas_eligible_status": cas_status,
        "corporate_action_adjustment_status": adj_clean,
        "endpoint_identifier": endpoint_identifier.strip(),
        "exchange_timezone": exchange_tz,
        "from_date": from_date,
        "historical_cas_eligibility_status": loaded.get("historical_cas_eligibility_status"),
        "instrument_key": validated_key,
        "interval": interval,
        "isin": key_isin,
        "manifest_digest_version": MANIFEST_DIGEST_VERSION,
        "provenance": str(provenance).strip(),
        "provider": clean_provider,
        "raw_file_path": raw_file_path.strip(),
        "record_count": record_count,
        "retrieved_at_utc": retrieved_at_utc,
        "schema_version": schema_version,
        "session_classification_version": loaded.get("session_classification_version"),
        "session_schedule_ids": list(loaded.get("session_schedule_ids") or ())
        if isinstance(loaded.get("session_schedule_ids"), (list, tuple))
        else None,
        "session_schedule_sources": list(loaded.get("session_schedule_sources") or ())
        if isinstance(loaded.get("session_schedule_sources"), (list, tuple))
        else None,
        "sha256": raw_sha256.lower(),
        "source_commit_sha": loaded.get("source_commit_sha"),
        "symbol": trading_symbol,
        "to_date": to_date,
    }
    semantic_sha256 = compute_manifest_semantic_digest(semantic_payload)

    return SourceManifestRef(
        provider=clean_provider,
        api_version=api_version.strip(),
        endpoint_identifier=endpoint_identifier.strip(),
        instrument_key=validated_key,
        trading_symbol=trading_symbol,
        interval=interval,
        from_date=from_date,
        to_date=to_date,
        exchange_timezone=exchange_tz,
        record_count=record_count,
        raw_file_path=raw_file_path.strip(),
        manifest_file_path=_relative_label(manifest_path, root=data_dir),
        raw_sha256=raw_sha256.lower(),
        corporate_action_adjustment_status=adj_clean,
        cas_eligible_at_retrieval=cas_eligible,
        cas_eligible_status=cas_status,
        cas_eligible_as_of_date=cas_as_of,
        provenance=str(provenance).strip(),
        retrieved_at_utc=retrieved_at_utc,
        isin=key_isin,
        schema_version=schema_version,
        manifest_semantic_sha256=semantic_sha256,
        manifest_digest_version=MANIFEST_DIGEST_VERSION,
        integrity_status=integrity_status,
    )


def resolve_and_verify_raw_artifact(
    source: SourceManifestRef,
    *,
    data_dir: Path,
) -> bytes:
    """Safely resolve a raw artifact within ``data_dir`` and verify its SHA256 digest."""
    root = data_dir.resolve()
    candidate = (root / source.raw_file_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise RawArtifactVerificationError(
            "Manifest 'raw_file_path' escapes configured data directory."
        ) from exc

    if not candidate.is_file():
        raise RawArtifactVerificationError(
            f"Referenced raw artifact does not exist: {source.raw_file_path}."
        )

    raw_bytes = candidate.read_bytes()
    actual_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    if not hmac.compare_digest(actual_sha256, source.raw_sha256):
        raise RawArtifactVerificationError(
            f"SHA256 mismatch for {source.raw_file_path}: "
            f"expected {source.raw_sha256}, computed {actual_sha256}."
        )
    return raw_bytes


def _serialize_raw_row(row: object) -> str:
    return json.dumps(row, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _is_finite_positive_number(value: object) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
        and float(value) > 0.0
    )


def _unique_schedules(
    schedules: Sequence[SessionSchedule],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    ids: list[str] = []
    seen_ids: set[str] = set()
    sources: list[str] = []
    seen_sources: set[str] = set()
    for schedule in schedules:
        if schedule.schedule_id not in seen_ids:
            seen_ids.add(schedule.schedule_id)
            ids.append(schedule.schedule_id)
        if schedule.source not in seen_sources:
            seen_sources.add(schedule.source)
            sources.append(schedule.source)
    return tuple(ids), tuple(sources)


def _aggregate_cas_status(
    statuses: set[str],
    *,
    cas_eligible: bool | None,
    historical_confirmed: bool,
    to_date: date | None,
) -> str:
    if not statuses:
        if to_date is not None and to_date < CAS_INITIAL_EFFECTIVE_DATE:
            return "NOT_APPLICABLE"
        if cas_eligible is not None and historical_confirmed:
            return "CONFIRMED_ELIGIBLE" if cas_eligible else "CONFIRMED_NOT_ELIGIBLE"
        return "NOT_ASSESSED"
    if len(statuses) == 1:
        return next(iter(statuses))
    return "MIXED"


def normalize_raw_artifact(
    source: SourceManifestRef,
    raw_bytes: bytes,
    *,
    ingested_at_utc: str | None = None,
    normalization_version: str = DEFAULT_NORMALIZATION_VERSION,
    calendar: ExchangeCalendar | None = None,
    historical_cas_eligibility_confirmed: bool = False,
    outlier_max_bar_range_pct: float = DEFAULT_OUTLIER_MAX_BAR_RANGE_PCT,
) -> NormalizationBatch:
    """Normalize raw Phase 1 historical bytes into canonical candles and quarantine records."""
    if not normalization_version.strip():
        raise CanonicalPipelineError("normalization_version must not be empty.")
    if not math.isfinite(outlier_max_bar_range_pct) or outlier_max_bar_range_pct <= 0.0:
        raise CanonicalPipelineError("outlier_max_bar_range_pct must be a finite positive float.")

    if not isinstance(historical_cas_eligibility_confirmed, bool):
        raise CanonicalPipelineError("historical_cas_eligibility_confirmed must be an actual bool.")
    if source.cas_eligible_at_retrieval is not None and not isinstance(
        source.cas_eligible_at_retrieval, bool
    ):
        raise CanonicalPipelineError("source.cas_eligible_at_retrieval must be bool or None.")
    norm_ver = normalization_version.strip()
    ingest_ts = ingested_at_utc if ingested_at_utc is not None else datetime.now(UTC).isoformat()
    retrieved_norm = _parse_strict_utc_watermark(
        source.retrieved_at_utc, label="SourceManifestRef 'retrieved_at_utc'"
    )
    retrieved_dt = datetime.fromisoformat(retrieved_norm)
    if source.exchange_timezone != DEFAULT_EXCHANGE_TIMEZONE:
        raise RawArtifactVerificationError(
            f"SourceManifestRef 'exchange_timezone' must be '{DEFAULT_EXCHANGE_TIMEZONE}' "
            f"(got '{source.exchange_timezone}')."
        )
    tz = ZoneInfo(DEFAULT_EXCHANGE_TIMEZONE)
    expected_exchange_offset = datetime(2025, 1, 2, 9, 15, tzinfo=tz).utcoffset()
    cal = calendar if calendar is not None else ExchangeCalendar()
    all_holidays = cal.holidays
    cas_as_of_date = _optional_iso_date(source.cas_eligible_as_of_date)
    from_date = _optional_iso_date(source.from_date)
    to_date = _optional_iso_date(source.to_date)

    try:
        payload = json.loads(
            raw_bytes.decode("utf-8"),
            parse_constant=lambda token: (_ for _ in ()).throw(
                ValueError(f"Invalid JSON constant {token}")
            ),
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise RawArtifactVerificationError(f"Malformed historical raw JSON: {exc}") from exc
    if not isinstance(payload, Mapping) or payload.get("status") != "success":
        raise RawArtifactVerificationError(
            "Raw payload must be a JSON object with status='success'."
        )
    data_obj = payload.get("data")
    if not isinstance(data_obj, Mapping) or not isinstance(data_obj.get("candles"), list):
        raise RawArtifactVerificationError("Raw payload missing 'data.candles' array.")
    raw_candles = data_obj["candles"]
    if len(raw_candles) != source.record_count:
        raise RawArtifactVerificationError(
            f"Raw candle count ({len(raw_candles)}) does not match manifest record_count "
            f"({source.record_count})."
        )

    schedules_by_date: dict[date, SessionSchedule] = {}
    non_override_statuses: set[str] = set()
    schedule_status_by_date: dict[date, str] = {}

    def _get_schedule(trading_date: date) -> tuple[SessionSchedule, str]:
        if trading_date not in schedules_by_date:
            resolved = resolve_session_schedule(
                trading_date,
                cas_eligible=source.cas_eligible_at_retrieval,
                cas_eligible_as_of_date=cas_as_of_date,
                historical_cas_eligibility_confirmed=historical_cas_eligibility_confirmed,
                special_session_bounds=cal.special_sessions.get(trading_date),
            )
            schedules_by_date[trading_date] = resolved.schedule
            schedule_status_by_date[trading_date] = resolved.eligibility_status
            if resolved.schedule.cas_applicability != "special_override":
                non_override_statuses.add(resolved.eligibility_status)
        return schedules_by_date[trading_date], schedule_status_by_date[trading_date]

    quarantine: list[QuarantineRecord] = []
    valid_candidates: list[CanonicalCandle] = []
    raw_payload_by_index: dict[int, str] = {}

    for idx, raw_row in enumerate(raw_candles):
        raw_payload_json = _serialize_raw_row(raw_row)
        raw_payload_by_index[idx] = raw_payload_json
        reasons: list[str] = []
        messages: list[str] = []
        quality_flags: list[str] = []

        orig_ts: str | None = None
        bar_start_utc: str | None = None
        bar_end_utc: str | None = None
        local_date_str: str | None = None
        local_time_str: str | None = None
        session_class: str | None = None
        schedule_id: str | None = None
        hist_cas_status: str | None = None
        utc_dt: datetime | None = None
        ist_dt: datetime | None = None

        if not isinstance(raw_row, list) or len(raw_row) < 6:
            quarantine.append(
                QuarantineRecord(
                    provider=source.provider,
                    source_raw_sha256=source.raw_sha256,
                    source_record_index=idx,
                    normalization_version=norm_ver,
                    schema_version=CANONICAL_SCHEMA_VERSION,
                    instrument_key=source.instrument_key,
                    trading_symbol=source.trading_symbol,
                    interval=source.interval,
                    original_source_timestamp=None,
                    bar_start_utc=None,
                    exchange_local_date=None,
                    exchange_local_time=None,
                    session_class=None,
                    session_classification_version=SESSION_CLASSIFICATION_VERSION,
                    session_schedule_id=None,
                    cas_eligible_status=source.cas_eligible_status,
                    historical_cas_eligibility_status=None,
                    corporate_action_adjustment_status=source.corporate_action_adjustment_status,
                    outcome=RowOutcome.QUARANTINED.value,
                    reason_codes=("MALFORMED_ROW",),
                    validation_messages=("Raw candle row must be an array with at least 6 items.",),
                    raw_payload_json=raw_payload_json,
                    ingested_at_utc=ingest_ts,
                    source_raw_file_path=source.raw_file_path,
                    source_manifest_file_path=source.manifest_file_path,
                )
            )
            continue

        # 1. Timestamp parsing using actual source timezone offset; canonical storage in UTC.
        raw_ts = raw_row[0]
        if not isinstance(raw_ts, str) or not raw_ts.strip():
            reasons.append("INVALID_TIMESTAMP_TYPE")
            messages.append("Candle timestamp must be a non-empty ISO 8601 string.")
        else:
            orig_ts = raw_ts.strip()
            try:
                parsed_ts = datetime.fromisoformat(orig_ts)
            except ValueError:
                reasons.append("UNPARSEABLE_TIMESTAMP")
                messages.append("Candle timestamp is not valid ISO 8601.")
            else:
                if parsed_ts.tzinfo is None or parsed_ts.utcoffset() is None:
                    reasons.append("MISSING_TIMEZONE")
                    messages.append("Candle timestamp lacks an explicit timezone offset.")
                else:
                    if parsed_ts.utcoffset() != expected_exchange_offset:
                        quality_flags.append("NON_EXCHANGE_SOURCE_OFFSET")
                    utc_dt = parsed_ts.astimezone(UTC)
                    ist_dt = utc_dt.astimezone(tz)
                    bar_start_utc = utc_dt.isoformat()
                    bar_end_dt = utc_dt + timedelta(minutes=EXPECTED_INTERVAL_MINUTES)
                    bar_end_utc = bar_end_dt.isoformat()
                    if bar_end_dt > retrieved_dt:
                        reasons.append("FORMING_OR_FUTURE_BAR_PAST_WATERMARK")
                        messages.append("Candle completes after source manifest retrieved_at_utc.")
                    local_date_str = ist_dt.date().isoformat()
                    local_time_str = ist_dt.time().isoformat()

                    on_grid = (
                        ist_dt.minute % EXPECTED_INTERVAL_MINUTES == 0
                        and ist_dt.second == 0
                        and ist_dt.microsecond == 0
                    )
                    if not on_grid:
                        reasons.append("OFF_INTERVAL_BOUNDARY")
                        messages.append("Timestamp does not align to 5-minute IST bar-start grid.")

                    bar_date = ist_dt.date()
                    if (from_date is not None and bar_date < from_date) or (
                        to_date is not None and bar_date > to_date
                    ):
                        reasons.append("OUTSIDE_MANIFEST_DATE_RANGE")
                        messages.append(
                            f"Candle IST date {bar_date.isoformat()} falls outside manifest "
                            f"range [{from_date}, {to_date}]."
                        )
                    bar_time = ist_dt.timetz().replace(tzinfo=None)
                    is_trading_day = _is_expected_trading_day(bar_date, cal, all_holidays)
                    schedule, day_status = _get_schedule(bar_date)
                    schedule_id = schedule.schedule_id
                    hist_cas_status = day_status
                    session_class = (
                        classify_bar_time(bar_time, schedule)
                        if is_trading_day
                        else SESSION_CLASS_UNCLASSIFIED_EXTENDED
                    )
                    if session_class == SESSION_CLASS_UNCLASSIFIED_EXTENDED:
                        if is_trading_day and is_ambiguous_cas_window_time(bar_time, schedule):
                            reasons.append("UNCONFIRMED_CAS_WINDOW_NOT_ASSESSED")
                            messages.append(
                                f"Bar falls in unconfirmed CAS-vs-non-CAS window "
                                f"({schedule.ambiguous_wall_window}) under "
                                f"'{schedule.schedule_id}'; quarantined without asserting "
                                "continuous or closing_auction."
                            )
                        else:
                            reasons.append("OUTSIDE_REGULAR_SESSION")
                            messages.append(
                                f"Bar falls outside trading schedule '{schedule.schedule_id}' "
                                f"(cas_eligible_status={source.cas_eligible_status})."
                            )

        # 2. Price & OHLC checks (never coerce bools; never repair bad prices).
        ohlc_raw = (
            ("open", raw_row[1]),
            ("high", raw_row[2]),
            ("low", raw_row[3]),
            ("close", raw_row[4]),
        )
        prices_ok = True
        parsed_prices: dict[str, float] = {}
        for field_name, val in ohlc_raw:
            if not _is_finite_positive_number(val):
                reasons.append("INVALID_PRICE")
                messages.append(f"Field '{field_name}' must be a finite positive number.")
                prices_ok = False
            else:
                parsed_prices[field_name] = float(val)

        if prices_ok:
            o = parsed_prices["open"]
            h = parsed_prices["high"]
            lo = parsed_prices["low"]
            c = parsed_prices["close"]
            if h < max(o, c):
                reasons.append("HIGH_BELOW_OPEN_CLOSE")
                messages.append("high must be >= max(open, close).")
            if lo > min(o, c):
                reasons.append("LOW_ABOVE_OPEN_CLOSE")
                messages.append("low must be <= min(open, close).")
            if h < lo:
                reasons.append("HIGH_BELOW_LOW")
                messages.append("high must be >= low.")
            if h >= lo and ((h - lo) / o) > outlier_max_bar_range_pct:
                quality_flags.append("HIGH_INTRABAR_RANGE_OUTLIER")

        # 3. Volume & open_interest checks (zero volume is preserved with ZERO_VOLUME flag).
        raw_vol = raw_row[5]
        parsed_vol: int | None = None
        if isinstance(raw_vol, bool) or not isinstance(raw_vol, int) or raw_vol < 0:
            reasons.append("INVALID_VOLUME")
            messages.append("volume must be a non-negative integer.")
        else:
            parsed_vol = raw_vol
            if parsed_vol == 0:
                quality_flags.append("ZERO_VOLUME")

        parsed_oi: int | None = None
        if len(raw_row) >= 7 and raw_row[6] is not None:
            raw_oi = raw_row[6]
            if isinstance(raw_oi, bool) or not isinstance(raw_oi, int) or raw_oi < 0:
                reasons.append("INVALID_OPEN_INTEREST")
                messages.append("open_interest must be a non-negative integer when provided.")
            else:
                parsed_oi = raw_oi

        if (
            reasons
            or utc_dt is None
            or ist_dt is None
            or bar_start_utc is None
            or bar_end_utc is None
            or local_date_str is None
            or local_time_str is None
            or orig_ts is None
            or session_class is None
            or schedule_id is None
            or hist_cas_status is None
            or parsed_vol is None
        ):
            quarantine.append(
                QuarantineRecord(
                    provider=source.provider,
                    source_raw_sha256=source.raw_sha256,
                    source_record_index=idx,
                    normalization_version=norm_ver,
                    schema_version=CANONICAL_SCHEMA_VERSION,
                    instrument_key=source.instrument_key,
                    trading_symbol=source.trading_symbol,
                    interval=source.interval,
                    original_source_timestamp=orig_ts,
                    bar_start_utc=bar_start_utc,
                    exchange_local_date=local_date_str,
                    exchange_local_time=local_time_str,
                    session_class=session_class,
                    session_classification_version=SESSION_CLASSIFICATION_VERSION,
                    session_schedule_id=schedule_id,
                    cas_eligible_status=source.cas_eligible_status,
                    historical_cas_eligibility_status=hist_cas_status,
                    corporate_action_adjustment_status=source.corporate_action_adjustment_status,
                    outcome=RowOutcome.QUARANTINED.value,
                    reason_codes=tuple(sorted(set(reasons))),
                    validation_messages=tuple(messages),
                    raw_payload_json=raw_payload_json,
                    ingested_at_utc=ingest_ts,
                    source_raw_file_path=source.raw_file_path,
                    source_manifest_file_path=source.manifest_file_path,
                )
            )
            continue

        valid_candidates.append(
            CanonicalCandle(
                exchange="NSE",
                segment="NSE_EQ",
                instrument_key=source.instrument_key,
                trading_symbol=source.trading_symbol,
                interval=source.interval,
                bar_start_utc=bar_start_utc,
                bar_end_utc=bar_end_utc,
                exchange_local_date=local_date_str,
                exchange_local_time=local_time_str,
                original_source_timestamp=orig_ts,
                open=parsed_prices["open"],
                high=parsed_prices["high"],
                low=parsed_prices["low"],
                close=parsed_prices["close"],
                volume=parsed_vol,
                open_interest=parsed_oi,
                session_class=session_class,
                session_classification_version=SESSION_CLASSIFICATION_VERSION,
                session_schedule_id=schedule_id,
                cas_eligible_status=source.cas_eligible_status,
                historical_cas_eligibility_status=hist_cas_status,
                provider=source.provider,
                source_raw_sha256=source.raw_sha256,
                source_record_index=idx,
                ingested_at_utc=ingest_ts,
                corporate_action_adjustment_status=source.corporate_action_adjustment_status,
                normalization_version=norm_ver,
                schema_version=CANONICAL_SCHEMA_VERSION,
                quality_flags=tuple(sorted(set(quality_flags))),
            )
        )

    # 4. In-batch duplicate resolution (deterministic by source_record_index).
    grouped: dict[str, list[CanonicalCandle]] = defaultdict(list)
    for candle in valid_candidates:
        grouped[candle.bar_start_utc].append(candle)

    accepted: list[CanonicalCandle] = []
    in_batch_dups_unchanged = 0
    in_batch_conflicts = 0
    for bar_ts in sorted(grouped):
        rows = sorted(grouped[bar_ts], key=lambda item: item.source_record_index)
        first = rows[0]
        if len(rows) == 1:
            accepted.append(first)
            continue
        first_map = first.replay_equivalence_map()
        # Within a single raw artifact, two distinct list entries cannot share
        # source_record_index, so only that field is ignored for in-batch dedup.
        in_batch_diffs = [
            diff_canonical_fields(
                first_map,
                candidate.replay_equivalence_map(),
                ignore_fields=("source_record_index",),
            )
            for candidate in rows[1:]
        ]
        if not any(in_batch_diffs):
            accepted.append(first)
            in_batch_dups_unchanged += len(rows) - 1
        else:
            changed_fields = sorted({name for diff in in_batch_diffs for name in diff})
            # Conflicting values within the same raw artifact: quarantine ALL colliding rows.
            in_batch_conflicts += len(rows)
            for row in rows:
                quarantine.append(
                    QuarantineRecord(
                        provider=row.provider,
                        source_raw_sha256=row.source_raw_sha256,
                        source_record_index=row.source_record_index,
                        normalization_version=row.normalization_version,
                        schema_version=row.schema_version,
                        instrument_key=row.instrument_key,
                        trading_symbol=row.trading_symbol,
                        interval=row.interval,
                        original_source_timestamp=row.original_source_timestamp,
                        bar_start_utc=row.bar_start_utc,
                        exchange_local_date=row.exchange_local_date,
                        exchange_local_time=row.exchange_local_time,
                        session_class=row.session_class,
                        session_classification_version=row.session_classification_version,
                        session_schedule_id=row.session_schedule_id,
                        cas_eligible_status=row.cas_eligible_status,
                        historical_cas_eligibility_status=row.historical_cas_eligibility_status,
                        corporate_action_adjustment_status=row.corporate_action_adjustment_status,
                        outcome=RowOutcome.SOURCE_CONFLICT.value,
                        reason_codes=("CONFLICTING_DUPLICATE_TIMESTAMP",),
                        validation_messages=(
                            "Multiple rows in the same raw artifact share this bar timestamp "
                            f"with conflicting fields ({', '.join(changed_fields)}); "
                            "all colliding rows quarantined for review.",
                        ),
                        raw_payload_json=raw_payload_by_index[row.source_record_index],
                        ingested_at_utc=ingest_ts,
                        source_raw_file_path=source.raw_file_path,
                        source_manifest_file_path=source.manifest_file_path,
                    )
                )

    accepted.sort(key=lambda c: c.bar_start_utc)
    quarantine.sort(key=lambda q: (q.source_record_index, q.outcome))

    # 5. Coverage calculated strictly from accepted, unique, valid candles.
    continuous_slots: dict[date, set[datetime]] = defaultdict(set)
    cas_slots: dict[date, set[datetime]] = defaultdict(set)
    for candle in accepted:
        ist_slot = datetime.fromisoformat(candle.bar_start_utc).astimezone(tz)
        d = ist_slot.date()
        if candle.session_class == SESSION_CLASS_CONTINUOUS:
            continuous_slots[d].add(ist_slot)
        elif candle.session_class == SESSION_CLASS_CLOSING_AUCTION:
            cas_slots[d].add(ist_slot)

    missing_trading_dates: list[str] = []
    calendar_authoritative = cal.calendar_complete or bool(cal.known_trading_dates)
    if from_date is not None and to_date is not None and from_date <= to_date:
        for day in _date_range(from_date, to_date):
            if _is_expected_trading_day(day, cal, all_holidays):
                _get_schedule(day)
                if day not in continuous_slots:
                    missing_trading_dates.append(day.isoformat())

    missing_cont: list[str] = []
    for d in sorted(continuous_slots):
        schedule, _ = _get_schedule(d)
        observed = continuous_slots[d]
        for slot in _expected_session_slots(
            d,
            start=schedule.continuous_start,
            end=schedule.continuous_end,
            step_min=EXPECTED_INTERVAL_MINUTES,
            tz=tz,
        ):
            if slot not in observed:
                missing_cont.append(slot.isoformat())

    missing_cas: list[str] = []
    for d in sorted(set(continuous_slots) | set(cas_slots)):
        schedule, _ = _get_schedule(d)
        if schedule.closing_auction_start is None or schedule.closing_auction_end is None:
            continue
        observed = cas_slots.get(d, set())
        for slot in _expected_session_slots(
            d,
            start=schedule.closing_auction_start,
            end=schedule.closing_auction_end,
            step_min=EXPECTED_INTERVAL_MINUTES,
            tz=tz,
        ):
            if slot not in observed:
                missing_cas.append(slot.isoformat())

    warnings: list[str] = []
    if not raw_candles:
        coverage_status = "NO_DATA"
        warnings.append("NO_DATA: raw artifact contains 0 candles.")
    else:
        has_unassessed_cas = "NOT_ASSESSED" in non_override_statuses
        if has_unassessed_cas:
            warnings.append(
                "HISTORICAL_CAS_ELIGIBILITY_NOT_ASSESSED: differing CAS-window bars "
                "were quarantined as unclassified_extended."
            )
        if (
            not calendar_authoritative
            or from_date is None
            or to_date is None
            or from_date > to_date
            or has_unassessed_cas
        ):
            coverage_status = "NOT_ASSESSED"
        elif missing_trading_dates or missing_cont or missing_cas:
            coverage_status = "INCOMPLETE"
        else:
            coverage_status = "COMPLETE"

    zero_vol_accepted = sum(1 for c in accepted if "ZERO_VOLUME" in c.quality_flags)
    outlier_accepted = sum(1 for c in accepted if "HIGH_INTRABAR_RANGE_OUTLIER" in c.quality_flags)
    cont_accepted = sum(1 for c in accepted if c.session_class == SESSION_CLASS_CONTINUOUS)
    cas_accepted = sum(1 for c in accepted if c.session_class == SESSION_CLASS_CLOSING_AUCTION)
    if zero_vol_accepted:
        warnings.append(
            f"ZERO_VOLUME_PRESERVED: {zero_vol_accepted} accepted bar(s) have volume=0."
        )
    if outlier_accepted:
        warnings.append(
            f"OUTLIER_FLAGGED_FOR_REVIEW: {outlier_accepted} accepted bar(s) exceed "
            f"{outlier_max_bar_range_pct:.0%} intrabar range threshold (not discarded)."
        )
    if missing_cont:
        warnings.append(f"MISSING_CONTINUOUS_INTERVALS: {len(missing_cont)} slot(s) missing.")
    if missing_cas:
        warnings.append(f"MISSING_CLOSING_AUCTION_INTERVALS: {len(missing_cas)} slot(s) missing.")
    if missing_trading_dates:
        warnings.append(
            f"MISSING_TRADING_DATES: {len(missing_trading_dates)} expected date(s) absent."
        )

    ordered_schedules = [schedules_by_date[d] for d in sorted(schedules_by_date)]
    sched_ids, sched_sources = _unique_schedules(ordered_schedules)
    hist_cas = _aggregate_cas_status(
        non_override_statuses,
        cas_eligible=source.cas_eligible_at_retrieval,
        historical_confirmed=historical_cas_eligibility_confirmed,
        to_date=to_date,
    )

    return NormalizationBatch(
        source=source,
        schema_version=CANONICAL_SCHEMA_VERSION,
        normalization_version=norm_ver,
        session_classification_version=SESSION_CLASSIFICATION_VERSION,
        session_schedule_ids=sched_ids,
        session_schedule_sources=sched_sources,
        historical_cas_eligibility_status=hist_cas,
        ingested_at_utc=ingest_ts,
        outlier_max_bar_range_pct=outlier_max_bar_range_pct,
        total_input_records=len(raw_candles),
        accepted_candles=tuple(accepted),
        quarantine_records=tuple(quarantine),
        in_batch_duplicates_unchanged=in_batch_dups_unchanged,
        in_batch_source_conflicts=in_batch_conflicts,
        zero_volume_accepted=zero_vol_accepted,
        outlier_flagged_accepted=outlier_accepted,
        continuous_accepted=cont_accepted,
        closing_auction_accepted=cas_accepted,
        missing_continuous_intervals=tuple(missing_cont),
        missing_closing_auction_intervals=tuple(missing_cas),
        missing_trading_dates=tuple(missing_trading_dates),
        coverage_status=coverage_status,
        warnings=tuple(warnings),
        raw_payload_by_index=raw_payload_by_index,
    )
