"""Reproducible historical completeness engine and missing-bar taxonomy.

Implements a strict 7-point ``COMPLETE`` policy:
1. Date coverage is explicitly defined (``from_date <= to_date``).
2. Instrument identity and active-life boundaries are sufficiently evidenced
   (``InstrumentLifecycle.verified == True`` with listing/delisting provenance).
3. Authoritative versioned calendar covers every date in ``[from_date, to_date]``.
4. Relevant session schedules are verified (no pending/unverified days, no
   ``NOT_ASSESSED`` historical CAS eligibility on/after 2026-08-03).
5. Every expected timestamp is accounted for (zero ``EXPECTED_BAR_MISSING`` /
   ``PROVIDER_RETURNED_NO_BAR``).
6. Every returned observation passed validation or carries an explicit quarantine
   classification (zero unresolved quarantine blocking completeness).
7. Zero unresolved acquisition failures or ``UNKNOWN`` gaps remain in range.

Valid zero-volume candles are preserved as ``ZERO_VOLUME_VALID`` and never
reclassified as missing bars.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import tempfile
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo

from fuzzy_journey.data.canonical.models import CanonicalCandle, QuarantineRecord
from fuzzy_journey.data.models import InstrumentLifecycle
from fuzzy_journey.data.validation.calendar import (
    CalendarDayType,
    CalendarSourceRef,
    ResolvedCalendarDay,
)
from fuzzy_journey.data.validation.candles import DEFAULT_EXCHANGE_TIMEZONE
from fuzzy_journey.data.validation.schedules import (
    SESSION_CLASS_CLOSING_AUCTION,
    SESSION_CLASS_CONTINUOUS,
    SESSION_CLASS_UNCLASSIFIED_EXTENDED,
    SESSION_CLASSIFICATION_VERSION,
)


class CalendarView(Protocol):
    """Structural interface satisfied by single and composite calendar snapshots."""

    @property
    def calendar_version(self) -> str: ...
    @property
    def snapshot_id(self) -> str: ...
    @property
    def sources(self) -> tuple[CalendarSourceRef, ...]: ...
    def is_complete_for_range(self, start: date, end: date) -> tuple[bool, str]: ...
    def resolve_day(
        self,
        trading_date: date,
        *,
        cas_eligible: bool | None = None,
        cas_eligible_as_of_date: date | None = None,
        historical_cas_eligibility_confirmed: bool = False,
    ) -> ResolvedCalendarDay: ...


COMPLETENESS_REPORT_SCHEMA_VERSION = "1.1"
_FAILED_CHUNK_STATUSES = frozenset({"FAILED_RETRYABLE", "FAILED_PERMANENT"})
_NO_DATA_CHUNK_STATUS = "SUCCEEDED_NO_DATA"
_SUCCEEDED_CHUNK_STATUS = "SUCCEEDED"


class ChunkStateView(Protocol):
    """Structural view of a durable backfill chunk record (keeps validation acyclic)."""

    @property
    def instrument_key(self) -> str: ...
    @property
    def interval(self) -> str: ...
    @property
    def from_date(self) -> str: ...
    @property
    def to_date(self) -> str: ...
    @property
    def status(self) -> str: ...
    @property
    def last_raw_sha256(self) -> str | None: ...


def _write_once_bytes(output_path: Path, encoded: bytes) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.exists():
        if output_path.read_bytes() == encoded:
            return
        raise FileExistsError(f"Refusing to overwrite immutable artifact {output_path.name}.")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{output_path.name}.", suffix=".tmp", dir=output_path.parent
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(tmp_path, output_path)
    finally:
        tmp_path.unlink(missing_ok=True)


class MissingBarReason(StrEnum):
    """Unified classification taxonomy for expected, absent, and special bars."""

    EXPECTED_BAR_MISSING = "EXPECTED_BAR_MISSING"
    EXCHANGE_CLOSED = "EXCHANGE_CLOSED"
    SPECIAL_SESSION_RULE = "SPECIAL_SESSION_RULE"
    OUTSIDE_INSTRUMENT_LIFETIME = "OUTSIDE_INSTRUMENT_LIFETIME"
    PROVIDER_RETURNED_NO_BAR = "PROVIDER_RETURNED_NO_BAR"
    ACQUISITION_FAILED = "ACQUISITION_FAILED"
    QUARANTINED = "QUARANTINED"
    DUPLICATE_DELIVERY = "DUPLICATE_DELIVERY"
    ZERO_VOLUME_VALID = "ZERO_VOLUME_VALID"
    UNKNOWN = "UNKNOWN"
    UNEXPECTED_CANONICAL_BAR = "UNEXPECTED_CANONICAL_BAR"
    CANONICAL_OBSERVATIONS_OUTSIDE_INSTRUMENT_LIFETIME = (
        "CANONICAL_OBSERVATIONS_OUTSIDE_INSTRUMENT_LIFETIME"
    )


@dataclass(frozen=True)
class SessionCompletenessRow:
    """Per-date completeness breakdown for deterministic JSON and CSV reporting."""

    trading_date: str
    day_type: str
    schedule_id: str | None
    schedule_verified: bool
    cas_eligibility_status: str
    expected_continuous_bars: int
    observed_valid_continuous_bars: int
    expected_closing_auction_bars: int
    observed_valid_closing_auction_bars: int
    missing_closing_auction_bars: int
    unexpected_observation_count: int
    zero_volume_valid_bars: int
    missing_expected_bars: int
    provider_no_bar_count: int
    quarantined_count: int
    acquisition_failed_count: int
    unknown_gap_count: int
    primary_reason_codes: tuple[str, ...]
    missing_timestamps_ist: tuple[str, ...]
    session_status: str
    unassessed_cas_observation_count: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "trading_date": self.trading_date,
            "day_type": self.day_type,
            "schedule_id": self.schedule_id,
            "schedule_verified": self.schedule_verified,
            "cas_eligibility_status": self.cas_eligibility_status,
            "expected_continuous_bars": self.expected_continuous_bars,
            "observed_valid_continuous_bars": self.observed_valid_continuous_bars,
            "expected_closing_auction_bars": self.expected_closing_auction_bars,
            "observed_valid_closing_auction_bars": self.observed_valid_closing_auction_bars,
            "missing_closing_auction_bars": self.missing_closing_auction_bars,
            "unassessed_cas_observation_count": self.unassessed_cas_observation_count,
            "unexpected_observation_count": self.unexpected_observation_count,
            "zero_volume_valid_bars": self.zero_volume_valid_bars,
            "missing_expected_bars": self.missing_expected_bars,
            "provider_no_bar_count": self.provider_no_bar_count,
            "quarantined_count": self.quarantined_count,
            "acquisition_failed_count": self.acquisition_failed_count,
            "unknown_gap_count": self.unknown_gap_count,
            "primary_reason_codes": list(self.primary_reason_codes),
            "missing_timestamps_ist": list(self.missing_timestamps_ist),
            "session_status": self.session_status,
        }


@dataclass(frozen=True)
class CompletenessReport:
    """Deterministic, reproducible completeness report across a requested range."""

    schema_version: str
    instrument_key: str
    trading_symbol: str | None
    isin: str | None
    interval: str
    requested_from_date: str
    requested_to_date: str
    lifecycle_verified: bool
    lifecycle_listing_date: str | None
    lifecycle_delisting_date: str | None
    calendar_version: str | None
    calendar_snapshot_id: str | None
    calendar_source_sha256s: tuple[str, ...]
    session_classification_version: str
    expected_bar_count: int
    observed_valid_bar_count: int
    expected_closing_auction_bar_count: int
    observed_valid_closing_auction_bar_count: int
    missing_closing_auction_bar_count: int
    unexpected_observation_count: int
    missing_expected_bar_count: int
    zero_volume_valid_bar_count: int
    quarantined_record_count: int
    duplicate_delivery_count: int
    acquisition_failure_count: int
    first_valid_bar_utc: str | None
    last_valid_bar_utc: str | None
    completeness_ratio: float | None
    unassessed_date_ranges: tuple[str, ...]
    source_raw_artifact_sha256s: tuple[str, ...]
    reason_counts: dict[str, int]
    sessions: tuple[SessionCompletenessRow, ...]
    final_status: str  # "COMPLETE" | "INCOMPLETE" | "NOT_ASSESSED" | "NO_DATA"
    blocking_reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "instrument_key": self.instrument_key,
            "trading_symbol": self.trading_symbol,
            "isin": self.isin,
            "interval": self.interval,
            "requested_from_date": self.requested_from_date,
            "requested_to_date": self.requested_to_date,
            "lifecycle_verified": self.lifecycle_verified,
            "lifecycle_listing_date": self.lifecycle_listing_date,
            "lifecycle_delisting_date": self.lifecycle_delisting_date,
            "calendar_version": self.calendar_version,
            "calendar_snapshot_id": self.calendar_snapshot_id,
            "calendar_source_sha256s": list(self.calendar_source_sha256s),
            "session_classification_version": self.session_classification_version,
            "expected_bar_count": self.expected_bar_count,
            "observed_valid_bar_count": self.observed_valid_bar_count,
            "expected_closing_auction_bar_count": self.expected_closing_auction_bar_count,
            "observed_valid_closing_auction_bar_count": (
                self.observed_valid_closing_auction_bar_count
            ),
            "missing_closing_auction_bar_count": self.missing_closing_auction_bar_count,
            "unexpected_observation_count": self.unexpected_observation_count,
            "missing_expected_bar_count": self.missing_expected_bar_count,
            "zero_volume_valid_bar_count": self.zero_volume_valid_bar_count,
            "quarantined_record_count": self.quarantined_record_count,
            "duplicate_delivery_count": self.duplicate_delivery_count,
            "acquisition_failure_count": self.acquisition_failure_count,
            "first_valid_bar_utc": self.first_valid_bar_utc,
            "last_valid_bar_utc": self.last_valid_bar_utc,
            "completeness_ratio": self.completeness_ratio,
            "unassessed_date_ranges": list(self.unassessed_date_ranges),
            "source_raw_artifact_sha256s": list(self.source_raw_artifact_sha256s),
            "reason_counts": dict(sorted(self.reason_counts.items())),
            "sessions": [s.to_dict() for s in self.sessions],
            "final_status": self.final_status,
            "blocking_reasons": list(self.blocking_reasons),
        }

    def to_csv(self) -> str:
        """Render per-session completeness rows deterministically as UTF-8 CSV."""
        buf = io.StringIO()
        fieldnames = [
            "trading_date",
            "day_type",
            "schedule_id",
            "schedule_verified",
            "cas_eligibility_status",
            "expected_continuous_bars",
            "observed_valid_continuous_bars",
            "expected_closing_auction_bars",
            "observed_valid_closing_auction_bars",
            "missing_closing_auction_bars",
            "unassessed_cas_observation_count",
            "unexpected_observation_count",
            "zero_volume_valid_bars",
            "missing_expected_bars",
            "provider_no_bar_count",
            "quarantined_count",
            "acquisition_failed_count",
            "unknown_gap_count",
            "primary_reason_codes",
            "session_status",
        ]
        writer = csv.DictWriter(buf, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        for row in self.sessions:
            writer.writerow(
                {
                    "trading_date": row.trading_date,
                    "day_type": row.day_type,
                    "schedule_id": row.schedule_id or "",
                    "schedule_verified": str(row.schedule_verified).lower(),
                    "cas_eligibility_status": row.cas_eligibility_status,
                    "expected_continuous_bars": row.expected_continuous_bars,
                    "observed_valid_continuous_bars": row.observed_valid_continuous_bars,
                    "expected_closing_auction_bars": row.expected_closing_auction_bars,
                    "observed_valid_closing_auction_bars": row.observed_valid_closing_auction_bars,
                    "missing_closing_auction_bars": row.missing_closing_auction_bars,
                    "unassessed_cas_observation_count": row.unassessed_cas_observation_count,
                    "unexpected_observation_count": row.unexpected_observation_count,
                    "zero_volume_valid_bars": row.zero_volume_valid_bars,
                    "missing_expected_bars": row.missing_expected_bars,
                    "provider_no_bar_count": row.provider_no_bar_count,
                    "quarantined_count": row.quarantined_count,
                    "acquisition_failed_count": row.acquisition_failed_count,
                    "unknown_gap_count": row.unknown_gap_count,
                    "primary_reason_codes": "|".join(row.primary_reason_codes),
                    "session_status": row.session_status,
                }
            )
        return buf.getvalue()


def _date_span(start: date, end: date) -> list[date]:
    days: list[date] = []
    cur = start
    while cur <= end:
        days.append(cur)
        cur += timedelta(days=1)
    return days


def _collapse_date_ranges(dates: Sequence[date]) -> tuple[str, ...]:
    if not dates:
        return ()
    ordered = sorted(set(dates))
    ranges: list[str] = []
    start = prev = ordered[0]
    for day in ordered[1:]:
        if day == prev + timedelta(days=1):
            prev = day
            continue
        ranges.append(
            start.isoformat() if start == prev else f"{start.isoformat()}..{prev.isoformat()}"
        )
        start = prev = day
    ranges.append(
        start.isoformat() if start == prev else f"{start.isoformat()}..{prev.isoformat()}"
    )
    return tuple(ranges)


def _chunk_covers_day(chunk: ChunkStateView, day: date) -> bool:
    return date.fromisoformat(chunk.from_date) <= day <= date.fromisoformat(chunk.to_date)


def evaluate_completeness(
    *,
    instrument_key: str,
    interval: str,
    from_date: date,
    to_date: date,
    candles: Sequence[CanonicalCandle],
    calendar_snapshot: CalendarView | None = None,
    lifecycle: InstrumentLifecycle | None = None,
    quarantine_records: Sequence[QuarantineRecord] = (),
    chunks: Sequence[ChunkStateView] = (),
    duplicate_delivery_count: int = 0,
    trading_symbol: str | None = None,
    isin: str | None = None,
    cas_eligible: bool | None = None,
    cas_eligible_as_of_date: date | None = None,
    historical_cas_eligibility_confirmed: bool = False,
    source_raw_artifact_sha256s: Sequence[str] = (),
) -> CompletenessReport:
    """Evaluate historical completeness under the strict 7-point ``COMPLETE`` policy."""
    if to_date < from_date:
        raise ValueError("to_date cannot precede from_date.")
    if duplicate_delivery_count < 0:
        raise ValueError("duplicate_delivery_count must be non-negative.")
    tz = ZoneInfo(DEFAULT_EXCHANGE_TIMEZONE)

    # Filter candles for this instrument/interval; preserve continuous vs CAS separation.
    valid_continuous_by_date: dict[date, set[datetime]] = defaultdict(set)
    valid_cas_by_date: dict[date, set[datetime]] = defaultdict(set)
    unclassified_extended_by_date: dict[date, set[datetime]] = defaultdict(set)
    zero_vol_by_date: dict[date, int] = defaultdict(int)
    valid_bar_starts: list[str] = []
    raw_artifact_hashes: set[str] = set(source_raw_artifact_sha256s)
    for c in candles:
        if c.instrument_key != instrument_key or c.interval != interval:
            continue
        raw_artifact_hashes.add(c.source_raw_sha256)
        ist_dt = datetime.fromisoformat(c.bar_start_utc.replace("Z", "+00:00")).astimezone(tz)
        d = ist_dt.date()
        if not (from_date <= d <= to_date):
            continue
        if c.session_class == SESSION_CLASS_CONTINUOUS:
            valid_continuous_by_date[d].add(ist_dt)
            valid_bar_starts.append(c.bar_start_utc)
            if c.volume == 0:
                zero_vol_by_date[d] += 1
        elif c.session_class == SESSION_CLASS_CLOSING_AUCTION:
            valid_cas_by_date[d].add(ist_dt)
            valid_bar_starts.append(c.bar_start_utc)
            if c.volume == 0:
                zero_vol_by_date[d] += 1
        elif c.session_class == SESSION_CLASS_UNCLASSIFIED_EXTENDED:
            unclassified_extended_by_date[d].add(ist_dt)

    quarantine_by_date: dict[date, dict[str, QuarantineRecord]] = defaultdict(dict)
    unplaced_quarantine = 0
    for q in quarantine_records:
        if q.instrument_key not in (None, instrument_key):
            continue
        raw_artifact_hashes.add(q.source_raw_sha256)
        if q.exchange_local_date:
            qd = date.fromisoformat(q.exchange_local_date)
            if from_date <= qd <= to_date:
                key = q.bar_start_utc or f"idx:{q.source_raw_sha256}:{q.source_record_index}"
                quarantine_by_date[qd][key] = q
        else:
            unplaced_quarantine += 1

    relevant_chunks = [
        ch
        for ch in chunks
        if ch.instrument_key == instrument_key
        and ch.interval == interval
        and not (
            date.fromisoformat(ch.to_date) < from_date or date.fromisoformat(ch.from_date) > to_date
        )
    ]
    for ch in relevant_chunks:
        if ch.last_raw_sha256:
            raw_artifact_hashes.add(ch.last_raw_sha256)

    blocking_reasons: list[str] = []
    reason_counts: dict[str, int] = defaultdict(int)
    if duplicate_delivery_count:
        reason_counts[MissingBarReason.DUPLICATE_DELIVERY.value] += duplicate_delivery_count

    lifecycle_key_matches = lifecycle is not None and lifecycle.instrument_key == instrument_key
    if lifecycle is None:
        blocking_reasons.append("INSTRUMENT_LIFECYCLE_UNVERIFIED")
    elif not lifecycle_key_matches:
        # Identity mismatch is independently actionable even when the supplied
        # lifecycle record is itself missing provenance fields.
        blocking_reasons.append("LIFECYCLE_INSTRUMENT_KEY_MISMATCH")
    elif not lifecycle.has_verified_provenance:
        blocking_reasons.append("INSTRUMENT_LIFECYCLE_UNVERIFIED")
    elif lifecycle.listing_date is None:
        blocking_reasons.append("LIFECYCLE_BOUNDARY_NOT_ASSESSED")

    cal_complete_in_range = False
    if calendar_snapshot is None:
        blocking_reasons.append("CALENDAR_SNAPSHOT_MISSING")
    else:
        cal_complete_in_range, cal_reason = calendar_snapshot.is_complete_for_range(
            from_date, to_date
        )
        if not cal_complete_in_range:
            blocking_reasons.append(f"CALENDAR_NOT_COMPLETE:{cal_reason}")

    acq_failed_chunks = sum(1 for ch in relevant_chunks if ch.status in _FAILED_CHUNK_STATUSES)
    if acq_failed_chunks > 0:
        blocking_reasons.append(f"ACQUISITION_FAILURES({acq_failed_chunks})")

    total_expected = 0
    total_observed = 0
    total_expected_cas = 0
    total_observed_cas = 0
    total_missing_cas = 0
    total_unexpected_observations = 0
    total_missing = 0
    total_zero_vol = 0
    total_quarantined = unplaced_quarantine
    if unplaced_quarantine:
        reason_counts[MissingBarReason.QUARANTINED.value] += unplaced_quarantine
        blocking_reasons.append(f"UNPLACED_QUARANTINED_RECORDS({unplaced_quarantine})")

    unassessed_days: list[date] = []
    session_rows: list[SessionCompletenessRow] = []

    for day in _date_span(from_date, to_date):
        day_chunks = [ch for ch in relevant_chunks if _chunk_covers_day(ch, day)]
        chunk_failed = any(ch.status in _FAILED_CHUNK_STATUSES for ch in day_chunks)
        chunk_no_data = any(ch.status == _NO_DATA_CHUNK_STATUS for ch in day_chunks)
        chunk_succeeded = any(ch.status == _SUCCEEDED_CHUNK_STATUS for ch in day_chunks)
        day_quarantined_map = quarantine_by_date.get(day, {})
        day_quarantined_count = len(day_quarantined_map)
        total_quarantined += day_quarantined_count
        if day_quarantined_count:
            reason_counts[MissingBarReason.QUARANTINED.value] += day_quarantined_count

        day_reasons: list[str] = []
        active_state = None
        if lifecycle is not None and lifecycle_key_matches:
            active_state = lifecycle.is_active_on(day)
        lifecycle_unassessed = active_state is None
        if lifecycle_unassessed:
            unassessed_days.append(day)
            day_reasons.append(MissingBarReason.UNKNOWN.value)
            reason_counts[MissingBarReason.UNKNOWN.value] += 1
            obs_count = len(valid_continuous_by_date.get(day, set()))
            cas_obs_count = len(valid_cas_by_date.get(day, set()))
            unclassified_obs_count = len(unclassified_extended_by_date.get(day, set()))
            if obs_count or cas_obs_count or unclassified_obs_count:
                blocking_reasons.append(
                    f"LIFECYCLE_BOUNDARY_NOT_ASSESSED_WITH_OBSERVATIONS:{day.isoformat()}"
                )

        if active_state is False:
            day_reasons.append(MissingBarReason.OUTSIDE_INSTRUMENT_LIFETIME.value)
            obs_count = len(valid_continuous_by_date.get(day, set()))
            cas_obs_count = len(valid_cas_by_date.get(day, set()))
            unclassified_obs_count = len(unclassified_extended_by_date.get(day, set()))
            outside_count = obs_count + cas_obs_count + unclassified_obs_count
            if outside_count:
                total_unexpected_observations += outside_count
                reason_counts[
                    MissingBarReason.CANONICAL_OBSERVATIONS_OUTSIDE_INSTRUMENT_LIFETIME.value
                ] += outside_count
                blocking_reasons.append(
                    "CANONICAL_OBSERVATIONS_OUTSIDE_INSTRUMENT_LIFETIME:"
                    f"{day.isoformat()}:{outside_count}"
                )
            reason_counts[MissingBarReason.OUTSIDE_INSTRUMENT_LIFETIME.value] += 1
            session_rows.append(
                SessionCompletenessRow(
                    trading_date=day.isoformat(),
                    day_type="outside_lifetime",
                    schedule_id=None,
                    schedule_verified=True,
                    cas_eligibility_status="NOT_APPLICABLE",
                    expected_continuous_bars=0,
                    observed_valid_continuous_bars=obs_count,
                    expected_closing_auction_bars=0,
                    observed_valid_closing_auction_bars=cas_obs_count,
                    missing_closing_auction_bars=0,
                    unexpected_observation_count=outside_count,
                    zero_volume_valid_bars=zero_vol_by_date.get(day, 0),
                    missing_expected_bars=0,
                    provider_no_bar_count=0,
                    quarantined_count=day_quarantined_count,
                    acquisition_failed_count=0,
                    unknown_gap_count=0,
                    primary_reason_codes=tuple(day_reasons),
                    missing_timestamps_ist=(),
                    session_status="OUTSIDE_LIFETIME",
                )
            )
            continue

        if calendar_snapshot is None:
            unassessed_days.append(day)
            obs_count = len(valid_continuous_by_date.get(day, set()))
            cas_obs_count = len(valid_cas_by_date.get(day, set()))
            zv = zero_vol_by_date.get(day, 0)
            total_observed += obs_count + cas_obs_count
            total_observed_cas += cas_obs_count
            total_zero_vol += zv
            if zv:
                reason_counts[MissingBarReason.ZERO_VOLUME_VALID.value] += zv
            if chunk_failed:
                day_reasons.append(MissingBarReason.ACQUISITION_FAILED.value)
                reason_counts[MissingBarReason.ACQUISITION_FAILED.value] += 1
            else:
                day_reasons.append(MissingBarReason.UNKNOWN.value)
                reason_counts[MissingBarReason.UNKNOWN.value] += 1
            session_rows.append(
                SessionCompletenessRow(
                    trading_date=day.isoformat(),
                    day_type="unknown_calendar",
                    schedule_id=None,
                    schedule_verified=False,
                    cas_eligibility_status="NOT_ASSESSED",
                    expected_continuous_bars=0,
                    observed_valid_continuous_bars=obs_count,
                    expected_closing_auction_bars=0,
                    observed_valid_closing_auction_bars=cas_obs_count,
                    missing_closing_auction_bars=0,
                    unassessed_cas_observation_count=(
                        cas_obs_count + len(unclassified_extended_by_date.get(day, set()))
                    ),
                    unexpected_observation_count=0,
                    zero_volume_valid_bars=zv,
                    missing_expected_bars=0,
                    provider_no_bar_count=0,
                    quarantined_count=day_quarantined_count,
                    acquisition_failed_count=1 if chunk_failed else 0,
                    unknown_gap_count=0 if chunk_failed else 1,
                    primary_reason_codes=tuple(day_reasons),
                    missing_timestamps_ist=(),
                    session_status="NOT_ASSESSED",
                )
            )
            continue

        resolved = calendar_snapshot.resolve_day(
            day,
            cas_eligible=cas_eligible,
            cas_eligible_as_of_date=cas_eligible_as_of_date,
            historical_cas_eligibility_confirmed=historical_cas_eligibility_confirmed,
        )
        if not resolved.is_trading_day:
            closed_observations = (
                len(valid_continuous_by_date.get(day, set()))
                + len(valid_cas_by_date.get(day, set()))
                + len(unclassified_extended_by_date.get(day, set()))
            )
            if (
                resolved.day_type == CalendarDayType.PENDING_SESSION.value
                or not resolved.is_verified
            ):
                unassessed_days.append(day)
                day_reasons.append(MissingBarReason.SPECIAL_SESSION_RULE.value)
                reason_counts[MissingBarReason.SPECIAL_SESSION_RULE.value] += 1
                status = "NOT_ASSESSED"
            else:
                day_reasons.append(MissingBarReason.EXCHANGE_CLOSED.value)
                reason_counts[MissingBarReason.EXCHANGE_CLOSED.value] += 1
                status = "CLOSED"
            if closed_observations and resolved.is_verified:
                total_unexpected_observations += closed_observations
                day_reasons.append(MissingBarReason.UNEXPECTED_CANONICAL_BAR.value)
                reason_counts[MissingBarReason.UNEXPECTED_CANONICAL_BAR.value] += (
                    closed_observations
                )
                blocking_reasons.append(
                    f"CANONICAL_OBSERVATIONS_ON_CLOSED_DATE:{day.isoformat()}:{closed_observations}"
                )
                status = "INCOMPLETE"
            session_rows.append(
                SessionCompletenessRow(
                    trading_date=day.isoformat(),
                    day_type=resolved.day_type,
                    schedule_id=None,
                    schedule_verified=resolved.is_verified,
                    cas_eligibility_status=resolved.eligibility_status,
                    expected_continuous_bars=0,
                    observed_valid_continuous_bars=len(valid_continuous_by_date.get(day, set())),
                    expected_closing_auction_bars=0,
                    observed_valid_closing_auction_bars=len(valid_cas_by_date.get(day, set())),
                    missing_closing_auction_bars=0,
                    unexpected_observation_count=closed_observations,
                    zero_volume_valid_bars=zero_vol_by_date.get(day, 0),
                    missing_expected_bars=0,
                    provider_no_bar_count=0,
                    quarantined_count=day_quarantined_count,
                    acquisition_failed_count=0,
                    unknown_gap_count=0,
                    primary_reason_codes=tuple(day_reasons),
                    missing_timestamps_ist=(),
                    session_status=status,
                )
            )
            continue

        if not resolved.is_verified:
            unassessed_days.append(day)
            day_reasons.append(MissingBarReason.UNKNOWN.value)
            reason_counts[MissingBarReason.UNKNOWN.value] += 1
            obs_continuous = len(valid_continuous_by_date.get(day, set()))
            obs_cas = len(valid_cas_by_date.get(day, set()))
            zv = zero_vol_by_date.get(day, 0)
            total_observed += obs_continuous + obs_cas
            total_observed_cas += obs_cas
            total_zero_vol += zv
            if zv:
                reason_counts[MissingBarReason.ZERO_VOLUME_VALID.value] += zv
            session_rows.append(
                SessionCompletenessRow(
                    trading_date=day.isoformat(),
                    day_type=resolved.day_type,
                    schedule_id=resolved.schedule.schedule_id if resolved.schedule else None,
                    schedule_verified=False,
                    cas_eligibility_status=resolved.eligibility_status,
                    expected_continuous_bars=0,
                    observed_valid_continuous_bars=obs_continuous,
                    expected_closing_auction_bars=0,
                    observed_valid_closing_auction_bars=obs_cas,
                    missing_closing_auction_bars=0,
                    unexpected_observation_count=0,
                    unassessed_cas_observation_count=(
                        obs_cas + len(unclassified_extended_by_date.get(day, set()))
                    ),
                    zero_volume_valid_bars=zv,
                    missing_expected_bars=0,
                    provider_no_bar_count=0,
                    quarantined_count=day_quarantined_count,
                    acquisition_failed_count=1 if chunk_failed else 0,
                    unknown_gap_count=1,
                    primary_reason_codes=tuple(day_reasons),
                    missing_timestamps_ist=(),
                    session_status="NOT_ASSESSED",
                )
            )
            continue

        if resolved.day_type in {
            CalendarDayType.SPECIAL_SESSION.value,
            CalendarDayType.MUHURAT_SESSION.value,
            CalendarDayType.SHORTENED_SESSION.value,
            CalendarDayType.TIMING_CHANGE.value,
        }:
            day_reasons.append(MissingBarReason.SPECIAL_SESSION_RULE.value)
            reason_counts[MissingBarReason.SPECIAL_SESSION_RULE.value] += 1

        if resolved.eligibility_status == "NOT_ASSESSED":
            unassessed_days.append(day)
            if "HISTORICAL_CAS_ELIGIBILITY_NOT_ASSESSED" not in blocking_reasons:
                blocking_reasons.append("HISTORICAL_CAS_ELIGIBILITY_NOT_ASSESSED")

        expected_slots = resolved.continuous_slots_ist
        expected_continuous_set = set(expected_slots)
        expected_cas_set = set(resolved.closing_auction_slots_ist)
        observed_set = valid_continuous_by_date.get(day, set())
        observed_cas_set = valid_cas_by_date.get(day, set())
        unclassified_set = unclassified_extended_by_date.get(day, set())
        cas_eligibility_unassessed = resolved.eligibility_status == "NOT_ASSESSED"
        unassessed_cas_count = (
            len(observed_cas_set) + len(unclassified_set) if cas_eligibility_unassessed else 0
        )
        unexpected_observations = observed_set - expected_continuous_set
        if not cas_eligibility_unassessed:
            unexpected_observations = (
                unexpected_observations | (observed_cas_set - expected_cas_set) | unclassified_set
            )
        elif unassessed_cas_count:
            day_reasons.append(MissingBarReason.SPECIAL_SESSION_RULE.value)
            reason_counts[MissingBarReason.SPECIAL_SESSION_RULE.value] += unassessed_cas_count
        unexpected_count = len(unexpected_observations)
        total_unexpected_observations += unexpected_count
        if unexpected_observations:
            reason_counts[MissingBarReason.UNEXPECTED_CANONICAL_BAR.value] += len(
                unexpected_observations
            )
            day_reasons.append(MissingBarReason.UNEXPECTED_CANONICAL_BAR.value)
            blocking_reasons.append(
                f"UNEXPECTED_CANONICAL_OBSERVATIONS:{day.isoformat()}:"
                f"{len(unexpected_observations)}"
            )
        zv = zero_vol_by_date.get(day, 0)
        if zv:
            day_reasons.append(MissingBarReason.ZERO_VOLUME_VALID.value)
            reason_counts[MissingBarReason.ZERO_VOLUME_VALID.value] += zv

        missing_continuous_slots = [slot for slot in expected_slots if slot not in observed_set]
        missing_cas_slots = [
            slot for slot in resolved.closing_auction_slots_ist if slot not in observed_cas_set
        ]
        missing_slots = [*missing_continuous_slots, *missing_cas_slots]
        expected_cas_count = len(expected_cas_set)
        observed_cas_count = len(observed_cas_set & expected_cas_set)
        missing_cas_count = len(missing_cas_slots)
        expected_continuous_count = len(expected_continuous_set)
        observed_continuous_count = len(observed_set & expected_continuous_set)
        expected_count = expected_continuous_count + expected_cas_count
        obs_count = observed_continuous_count + observed_cas_count
        total_expected += expected_count
        total_observed += obs_count
        total_expected_cas += expected_cas_count
        total_observed_cas += observed_cas_count
        total_missing_cas += missing_cas_count
        total_zero_vol += zv

        provider_no_bar = 0
        acq_fail_count = 0
        unknown_gap_count = 0
        missing_count = len(missing_slots)
        total_missing += missing_count

        if missing_slots:
            if chunk_failed:
                acq_fail_count = missing_count
                reason_counts[MissingBarReason.ACQUISITION_FAILED.value] += missing_count
                day_reasons.append(MissingBarReason.ACQUISITION_FAILED.value)
            elif day_quarantined_count > 0:
                reason_counts[MissingBarReason.EXPECTED_BAR_MISSING.value] += missing_count
                day_reasons.append(MissingBarReason.QUARANTINED.value)
                day_reasons.append(MissingBarReason.EXPECTED_BAR_MISSING.value)
            elif chunk_no_data or chunk_succeeded:
                provider_no_bar = missing_count
                reason_counts[MissingBarReason.PROVIDER_RETURNED_NO_BAR.value] += missing_count
                reason_counts[MissingBarReason.EXPECTED_BAR_MISSING.value] += missing_count
                day_reasons.append(MissingBarReason.PROVIDER_RETURNED_NO_BAR.value)
            elif not day_chunks:
                unknown_gap_count = missing_count
                reason_counts[MissingBarReason.UNKNOWN.value] += missing_count
                day_reasons.append(MissingBarReason.UNKNOWN.value)
            else:
                reason_counts[MissingBarReason.EXPECTED_BAR_MISSING.value] += missing_count
                day_reasons.append(MissingBarReason.EXPECTED_BAR_MISSING.value)

        if (
            lifecycle_unassessed
            or not resolved.is_verified
            or resolved.eligibility_status == "NOT_ASSESSED"
        ):
            sess_status = "NOT_ASSESSED"
        elif missing_slots or day_quarantined_count > 0 or chunk_failed:
            sess_status = "INCOMPLETE"
        else:
            sess_status = "COMPLETE"

        session_rows.append(
            SessionCompletenessRow(
                trading_date=day.isoformat(),
                day_type=resolved.day_type,
                schedule_id=resolved.schedule.schedule_id if resolved.schedule else None,
                schedule_verified=resolved.is_verified,
                cas_eligibility_status=resolved.eligibility_status,
                expected_continuous_bars=expected_continuous_count,
                observed_valid_continuous_bars=observed_continuous_count,
                expected_closing_auction_bars=expected_cas_count,
                observed_valid_closing_auction_bars=observed_cas_count,
                missing_closing_auction_bars=missing_cas_count,
                unexpected_observation_count=unexpected_count,
                unassessed_cas_observation_count=unassessed_cas_count,
                zero_volume_valid_bars=zv,
                missing_expected_bars=missing_count,
                provider_no_bar_count=provider_no_bar,
                quarantined_count=day_quarantined_count,
                acquisition_failed_count=acq_fail_count,
                unknown_gap_count=unknown_gap_count,
                primary_reason_codes=tuple(dict.fromkeys(day_reasons)),
                missing_timestamps_ist=tuple(s.isoformat() for s in missing_slots),
                session_status=sess_status,
            )
        )

    if total_missing > 0:
        blocking_reasons.append(f"MISSING_EXPECTED_BARS({total_missing})")
    if total_quarantined > 0:
        blocking_reasons.append(f"QUARANTINED_RECORDS({total_quarantined})")
    if any(r.unknown_gap_count > 0 for r in session_rows):
        blocking_reasons.append("UNKNOWN_GAPS_PRESENT")

    all_expected_no_bar = total_expected > 0 and all(
        r.provider_no_bar_count == (r.expected_continuous_bars + r.expected_closing_auction_bars)
        for r in session_rows
        if (r.expected_continuous_bars + r.expected_closing_auction_bars) > 0
    )
    if blocking_reasons or unassessed_days:
        incomplete_prefixes = (
            "MISSING_EXPECTED_BARS",
            "ACQUISITION_FAILURES",
            "QUARANTINED_RECORDS",
            "CANONICAL_OBSERVATIONS_ON_CLOSED_DATE",
            "CANONICAL_OBSERVATIONS_OUTSIDE_INSTRUMENT_LIFETIME",
            "UNEXPECTED_CANONICAL_OBSERVATIONS",
        )
        has_confirmed_incompleteness = (
            total_missing > 0
            or acq_failed_chunks > 0
            or total_quarantined > 0
            or any(reason.startswith(incomplete_prefixes) for reason in blocking_reasons)
        )
        final_status = "INCOMPLETE" if has_confirmed_incompleteness else "NOT_ASSESSED"
    elif total_observed == 0 and total_expected > 0 and all_expected_no_bar:
        final_status = "NO_DATA"
    elif total_expected == 0:
        final_status = "NOT_ASSESSED"
        blocking_reasons.append("NO_EXPECTED_TRADING_SESSIONS_IN_RANGE")
    else:
        final_status = "COMPLETE"

    ratio = (total_observed / total_expected) if total_expected > 0 else None
    valid_bar_starts.sort()
    cal_shas = (
        tuple(sorted({s.sha256 for s in calendar_snapshot.sources if s.sha256}))
        if calendar_snapshot is not None
        else ()
    )
    return CompletenessReport(
        schema_version=COMPLETENESS_REPORT_SCHEMA_VERSION,
        instrument_key=instrument_key,
        trading_symbol=trading_symbol,
        isin=isin,
        interval=interval,
        requested_from_date=from_date.isoformat(),
        requested_to_date=to_date.isoformat(),
        lifecycle_verified=bool(
            lifecycle
            and lifecycle.instrument_key == instrument_key
            and lifecycle.has_verified_provenance
        ),
        lifecycle_listing_date=(
            lifecycle.listing_date.isoformat() if lifecycle and lifecycle.listing_date else None
        ),
        lifecycle_delisting_date=(
            lifecycle.delisting_date.isoformat() if lifecycle and lifecycle.delisting_date else None
        ),
        calendar_version=calendar_snapshot.calendar_version if calendar_snapshot else None,
        calendar_snapshot_id=calendar_snapshot.snapshot_id if calendar_snapshot else None,
        calendar_source_sha256s=cal_shas,
        session_classification_version=SESSION_CLASSIFICATION_VERSION,
        expected_bar_count=total_expected,
        observed_valid_bar_count=total_observed,
        expected_closing_auction_bar_count=total_expected_cas,
        observed_valid_closing_auction_bar_count=total_observed_cas,
        missing_closing_auction_bar_count=total_missing_cas,
        unexpected_observation_count=total_unexpected_observations,
        missing_expected_bar_count=total_missing,
        zero_volume_valid_bar_count=total_zero_vol,
        quarantined_record_count=total_quarantined,
        duplicate_delivery_count=duplicate_delivery_count,
        acquisition_failure_count=acq_failed_chunks,
        first_valid_bar_utc=valid_bar_starts[0] if valid_bar_starts else None,
        last_valid_bar_utc=valid_bar_starts[-1] if valid_bar_starts else None,
        completeness_ratio=ratio,
        unassessed_date_ranges=_collapse_date_ranges(unassessed_days),
        source_raw_artifact_sha256s=tuple(sorted(raw_artifact_hashes)),
        reason_counts=dict(sorted(reason_counts.items())),
        sessions=tuple(session_rows),
        final_status=final_status,
        blocking_reasons=tuple(dict.fromkeys(blocking_reasons)),
    )


def write_completeness_report(
    report: CompletenessReport,
    *,
    json_path: Path | None = None,
    csv_path: Path | None = None,
) -> tuple[Path | None, Path | None]:
    """Persist deterministic JSON and/or CSV without overwriting prior evidence."""
    target_json: Path | None = None
    if json_path is not None:
        encoded_json = (
            json.dumps(report.to_dict(), indent=2, sort_keys=True, allow_nan=False) + "\n"
        ).encode("utf-8")
        target_json = json_path
        if target_json.exists() and target_json.read_bytes() != encoded_json:
            suffix = hashlib.sha256(encoded_json).hexdigest()[:16]
            target_json = target_json.with_name(f"{target_json.stem}_{suffix}{target_json.suffix}")
        _write_once_bytes(target_json, encoded_json)
        digest = hashlib.sha256(encoded_json).hexdigest()
        _write_once_bytes(
            target_json.with_suffix(target_json.suffix + ".sha256"),
            (digest + "\n").encode("ascii"),
        )

    saved_csv: Path | None = None
    if csv_path is not None:
        encoded_csv = report.to_csv().encode("utf-8")
        target = csv_path
        if target.exists() and target.read_bytes() != encoded_csv:
            suffix = hashlib.sha256(encoded_csv).hexdigest()[:16]
            target = target.with_name(f"{target.stem}_{suffix}{target.suffix}")
        _write_once_bytes(target, encoded_csv)
        saved_csv = target
    return target_json, saved_csv
