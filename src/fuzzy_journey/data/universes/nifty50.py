"""Strict point-in-time NIFTY 50 membership registry loader and validator.

Invariants enforced on load:
- Non-overlapping membership intervals per ``security_id``.
- ``effective_to is None`` or ``effective_to > effective_from``.
- ``announcement_date <= effective_from`` when known (changes never take effect
  on announcement date).
- For every calendar date in ``[coverage_start, coverage_end]``, active count
  must equal ``50 + len(evidenced_temporary_spinoff_windows active on date)``.
  Unexpected 49, 51, overlap, or gap fails closed with :class:`UniverseRegistryError`.
- Source references must resolve and carry valid 64-char lowercase SHA-256 digests
  and timezone-aware UTC retrieval timestamps.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from types import MappingProxyType

from fuzzy_journey.data.models import IndexDefinition

NIFTY50_REGISTRY_SCHEMA_VERSION = "1.0"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_VALID_EVENT_TYPES = frozenset(
    {
        "baseline_constituent",
        "inclusion",
        "exclusion",
        "merger",
        "demerger",
        "rename",
        "identity-change",
        "other",
    }
)
_VALID_EVIDENCE_STATUSES = frozenset({"VERIFIED", "PARTIAL", "UNVERIFIED"})
_VALID_AVAILABILITY = frozenset({"AVAILABLE_IN_BOD", "UNAVAILABLE_PROVIDER_DELISTED"})


class UniverseRegistryError(ValueError):
    """Raised when a point-in-time index membership registry is malformed or inconsistent."""


def _parse_iso_date(raw: object, label: str) -> date:
    if not isinstance(raw, str) or not _DATE_RE.fullmatch(raw.strip()):
        raise UniverseRegistryError(f"{label} must be a YYYY-MM-DD date string.")
    try:
        return date.fromisoformat(raw.strip())
    except ValueError as exc:
        raise UniverseRegistryError(f"{label} has invalid calendar date {raw!r}.") from exc


def _parse_opt_iso_date(raw: object, label: str) -> date | None:
    if raw is None:
        return None
    return _parse_iso_date(raw, label)


def _parse_utc_iso(raw: object, label: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise UniverseRegistryError(f"{label} must be a non-empty UTC ISO 8601 string.")
    cleaned = raw.strip()
    norm = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
    try:
        parsed = datetime.fromisoformat(norm)
    except ValueError as exc:
        raise UniverseRegistryError(f"{label} is invalid ISO 8601: {raw!r}.") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise UniverseRegistryError(f"{label} must be timezone-aware UTC (+00:00).")
    return parsed.isoformat()


def _require_sha256(raw: object, label: str) -> str:
    if not isinstance(raw, str) or _SHA256_RE.fullmatch(raw.strip()) is None:
        raise UniverseRegistryError(f"{label} must be a 64-character lowercase hex SHA-256.")
    return raw.strip()


def _require_nonempty_str(raw: object, label: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise UniverseRegistryError(f"{label} must be a non-empty string.")
    return raw.strip()


@dataclass(frozen=True)
class RegistrySourceRef:
    """Primary-source document archived and hashed for membership evidence."""

    source_id: str
    source_url: str
    title: str
    circular_ref: str
    publication_date: date
    archived_path: str
    sha256: str
    retrieved_at_utc: str


@dataclass(frozen=True)
class IdentityTransition:
    """Sourced symbol or company-name transition preserving the same security ISIN."""

    effective_date: date
    event_type: str
    old_symbol: str
    new_symbol: str
    old_name: str
    new_name: str
    source_ref: str


@dataclass(frozen=True)
class SpinoffWindow:
    """Evidenced temporary demerger spin-off window permitting an extra index constituent."""

    security_id: str
    trading_symbol: str
    effective_from: date
    effective_to: date
    parent_symbol: str
    source_refs: tuple[str, ...]


@dataclass(frozen=True)
class MembershipPeriod:
    """One non-overlapping point-in-time NIFTY 50 constituent interval.

    ``effective_from`` is inclusive; ``effective_to`` is exclusive (``None`` means active).
    """

    index_symbol: str
    security_id: str
    trading_symbol: str
    historical_symbols: tuple[str, ...]
    company_name: str
    isin: str | None
    instrument_key: str | None
    instrument_key_verified_bod_date: date | None
    effective_from: date
    effective_to: date | None
    announcement_date: date | None
    event_type: str
    is_temporary_spinoff: bool
    trading_listed_from: date | None
    source_refs: tuple[str, ...]
    identity_transitions: tuple[IdentityTransition, ...]
    evidence_status: str
    reason: str
    provider_availability: str

    def is_active_on(self, trading_date: date) -> bool:
        """Return True when ``trading_date`` falls inside ``[effective_from, effective_to)``."""
        return trading_date >= self.effective_from and (
            self.effective_to is None or trading_date < self.effective_to
        )

    def overlaps_range(self, start: date, end: date) -> tuple[date, date] | None:
        """Return inclusive overlap ``(ov_start, ov_end)`` with ``[start, end]``, or None."""
        ov_start = max(start, self.effective_from)
        last_member_day = (
            self.effective_to - timedelta(days=1) if self.effective_to is not None else end
        )
        ov_end = min(end, last_member_day)
        if ov_end < ov_start:
            return None
        return (ov_start, ov_end)


@dataclass(frozen=True)
class Nifty50Registry:
    """Validated, immutable point-in-time NIFTY 50 universe registry."""

    schema_version: str
    registry_id: str
    registry_version: str
    prior_registry_sha256: str | None
    registry_sha256: str
    index_symbol: str
    coverage_start: date
    coverage_end: date
    index_definition: IndexDefinition
    sources: Mapping[str, RegistrySourceRef]
    spinoff_windows: tuple[SpinoffWindow, ...]
    membership_periods: tuple[MembershipPeriod, ...]
    starting_snapshot_note: str
    bod_master_sha256: str
    bod_master_file_name: str
    bod_master_snapshot_date: date

    def __post_init__(self) -> None:
        if self.index_symbol != "NIFTY 50":
            raise UniverseRegistryError(
                f"Registry index_symbol must be 'NIFTY 50' (got {self.index_symbol!r})."
            )
        if self.coverage_end < self.coverage_start:
            raise UniverseRegistryError("coverage_end precedes coverage_start.")
        object.__setattr__(self, "sources", MappingProxyType(dict(self.sources)))
        object.__setattr__(self, "spinoff_windows", tuple(self.spinoff_windows))
        object.__setattr__(self, "membership_periods", tuple(self.membership_periods))
        self._validate_invariants()

    def _validate_invariants(self) -> None:
        known_sources = set(self.sources)
        if not known_sources:
            raise UniverseRegistryError("Registry must define at least one primary source.")

        for sw in self.spinoff_windows:
            if sw.effective_to <= sw.effective_from:
                raise UniverseRegistryError(
                    f"Spinoff window for {sw.trading_symbol} has invalid bounds."
                )
            for ref in sw.source_refs:
                if ref not in known_sources:
                    raise UniverseRegistryError(
                        f"Spinoff window {sw.trading_symbol} references unknown source {ref!r}."
                    )

        # Group intervals by security_id and enforce non-overlap.
        by_sec: dict[str, list[MembershipPeriod]] = {}
        for period in self.membership_periods:
            if period.index_symbol != "NIFTY 50":
                raise UniverseRegistryError(
                    f"Unexpected index_symbol {period.index_symbol!r} for {period.trading_symbol}."
                )
            if period.event_type not in _VALID_EVENT_TYPES:
                raise UniverseRegistryError(f"Invalid event_type {period.event_type!r}.")
            if period.evidence_status not in _VALID_EVIDENCE_STATUSES:
                raise UniverseRegistryError(f"Invalid evidence_status {period.evidence_status!r}.")
            if period.provider_availability not in _VALID_AVAILABILITY:
                raise UniverseRegistryError(
                    f"Invalid provider_availability {period.provider_availability!r}."
                )
            if period.effective_to is not None and period.effective_to <= period.effective_from:
                raise UniverseRegistryError(
                    f"Membership period for {period.trading_symbol} has effective_to "
                    "<= effective_from."
                )
            if period.announcement_date is not None:
                if period.event_type in {"inclusion", "demerger"}:
                    if period.announcement_date > period.effective_from:
                        raise UniverseRegistryError(
                            f"Membership period for {period.trading_symbol} has announcement_date "
                            f"({period.announcement_date}) after effective_from "
                            f"({period.effective_from})."
                        )
                elif (
                    period.event_type in {"exclusion", "merger"}
                    and period.effective_to is not None
                    and period.announcement_date > period.effective_to
                ):
                    raise UniverseRegistryError(
                        f"Exit period for {period.trading_symbol} has announcement_date "
                        f"({period.announcement_date}) after effective_to "
                        f"({period.effective_to})."
                    )
            if not period.source_refs:
                raise UniverseRegistryError(
                    f"Membership period for {period.trading_symbol} lacks source_refs."
                )
            for ref in period.source_refs:
                if ref not in known_sources:
                    raise UniverseRegistryError(
                        f"Membership period for {period.trading_symbol} references unknown "
                        f"source {ref!r}."
                    )
            for tr in period.identity_transitions:
                if tr.source_ref not in known_sources:
                    raise UniverseRegistryError(
                        f"Identity transition for {period.trading_symbol} references unknown "
                        f"source {tr.source_ref!r}."
                    )
            if (
                period.instrument_key is not None
                and period.isin is not None
                and period.instrument_key != f"NSE_EQ|{period.isin}"
            ):
                raise UniverseRegistryError(
                    f"instrument_key {period.instrument_key!r} does not match ISIN {period.isin!r}."
                )
            by_sec.setdefault(period.security_id, []).append(period)

        for sec_id, sec_periods in by_sec.items():
            ordered = sorted(sec_periods, key=lambda p: p.effective_from)
            for prev, curr in itertools.pairwise(ordered):
                if prev.effective_to is None or curr.effective_from < prev.effective_to:
                    raise UniverseRegistryError(
                        f"Overlapping membership intervals for security_id {sec_id!r}."
                    )

        # Verify exact constituent count on EVERY date in [coverage_start, coverage_end].
        cursor = self.coverage_start
        while cursor <= self.coverage_end:
            active = [p for p in self.membership_periods if p.is_active_on(cursor)]
            active_ids = {p.security_id for p in active}
            if len(active_ids) != len(active):
                raise UniverseRegistryError(
                    f"Duplicate active security_id on {cursor.isoformat()}."
                )
            evidenced_spinoffs = [
                sw for sw in self.spinoff_windows if sw.effective_from <= cursor < sw.effective_to
            ]
            expected_count = 50 + len(evidenced_spinoffs)
            if len(active) != expected_count:
                raise UniverseRegistryError(
                    f"Constituent count invariant violated on {cursor.isoformat()}: "
                    f"observed {len(active)}, expected {expected_count} "
                    f"(50 + {len(evidenced_spinoffs)} evidenced temporary spin-offs)."
                )
            for sw in evidenced_spinoffs:
                if sw.security_id not in active_ids:
                    raise UniverseRegistryError(
                        f"Evidenced spin-off {sw.trading_symbol} missing from active set on "
                        f"{cursor.isoformat()}."
                    )
            cursor += timedelta(days=1)

    def active_constituents_on(self, trading_date: date) -> tuple[MembershipPeriod, ...]:
        """Return sorted active constituent periods for ``trading_date``."""
        if trading_date < self.coverage_start or trading_date > self.coverage_end:
            raise UniverseRegistryError(
                f"Date {trading_date.isoformat()} lies outside registry coverage "
                f"[{self.coverage_start.isoformat()}, {self.coverage_end.isoformat()}]."
            )
        active = [p for p in self.membership_periods if p.is_active_on(trading_date)]
        return tuple(sorted(active, key=lambda p: p.trading_symbol))

    def membership_intervals_for_range(
        self, start: date, end: date
    ) -> tuple[tuple[MembershipPeriod, date, date], ...]:
        """Return ``(period, inclusive_start, inclusive_end)`` overlapping ``[start, end]``."""
        if end < start:
            raise UniverseRegistryError("Range end precedes start.")
        result: list[tuple[MembershipPeriod, date, date]] = []
        for period in self.membership_periods:
            overlap = period.overlaps_range(start, end)
            if overlap is not None:
                result.append((period, overlap[0], overlap[1]))
        return tuple(sorted(result, key=lambda item: (item[0].trading_symbol, item[1], item[2])))

    def is_in_index(self, instrument_key_or_sec_id: str, trading_date: date) -> bool:
        """Return True iff the given key/security_id was an active NIFTY 50 constituent."""
        target = instrument_key_or_sec_id.strip()
        return any(
            (p.instrument_key == target or p.security_id == target) and p.is_active_on(trading_date)
            for p in self.membership_periods
        )

    def all_unique_securities(self) -> tuple[str, ...]:
        """Return sorted unique ``security_id`` values across the full registry."""
        return tuple(sorted({p.security_id for p in self.membership_periods}))

    def verified_date_summary(self) -> tuple[int, int]:
        """Return ``(fully_verified_dates, partial_dates)`` across registry coverage."""
        verified = 0
        partial = 0
        cursor = self.coverage_start
        while cursor <= self.coverage_end:
            active = self.active_constituents_on(cursor)
            if all(p.evidence_status == "VERIFIED" for p in active):
                verified += 1
            else:
                partial += 1
            cursor += timedelta(days=1)
        return verified, partial


def load_nifty50_registry(path: Path) -> Nifty50Registry:
    """Load, verify SHA-256, and strictly validate a NIFTY 50 membership registry JSON."""
    if not path.is_file():
        raise UniverseRegistryError(f"NIFTY 50 registry not found: {path}")
    raw_bytes = path.read_bytes()
    registry_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UniverseRegistryError(f"Malformed registry JSON {path.name}: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise UniverseRegistryError("Registry JSON root must be an object.")

    schema_version = _require_nonempty_str(payload.get("schema_version"), "schema_version")
    if schema_version != NIFTY50_REGISTRY_SCHEMA_VERSION:
        raise UniverseRegistryError(
            f"Unsupported registry schema_version {schema_version!r} "
            f"(expected {NIFTY50_REGISTRY_SCHEMA_VERSION!r})."
        )

    raw_sources = payload.get("sources")
    if not isinstance(raw_sources, Sequence) or isinstance(raw_sources, (str, bytes)):
        raise UniverseRegistryError("Registry 'sources' must be a JSON array.")
    sources: dict[str, RegistrySourceRef] = {}
    for idx, item in enumerate(raw_sources):
        if not isinstance(item, Mapping):
            raise UniverseRegistryError(f"sources[{idx}] must be an object.")
        sid = _require_nonempty_str(item.get("source_id"), f"sources[{idx}].source_id")
        if sid in sources:
            raise UniverseRegistryError(f"Duplicate source_id {sid!r}.")
        sources[sid] = RegistrySourceRef(
            source_id=sid,
            source_url=_require_nonempty_str(item.get("source_url"), f"sources[{idx}].source_url"),
            title=_require_nonempty_str(item.get("title"), f"sources[{idx}].title"),
            circular_ref=_require_nonempty_str(
                item.get("circular_ref"), f"sources[{idx}].circular_ref"
            ),
            publication_date=_parse_iso_date(
                item.get("publication_date"), f"sources[{idx}].publication_date"
            ),
            archived_path=_require_nonempty_str(
                item.get("archived_path"), f"sources[{idx}].archived_path"
            ),
            sha256=_require_sha256(item.get("sha256"), f"sources[{idx}].sha256"),
            retrieved_at_utc=_parse_utc_iso(
                item.get("retrieved_at_utc"), f"sources[{idx}].retrieved_at_utc"
            ),
        )

    raw_idx_def = payload.get("index_definition")
    if not isinstance(raw_idx_def, Mapping):
        raise UniverseRegistryError("Registry missing 'index_definition' object.")
    idx_def = IndexDefinition(
        index_symbol=_require_nonempty_str(
            raw_idx_def.get("index_symbol"), "index_definition.index_symbol"
        ),
        instrument_key=_require_nonempty_str(
            raw_idx_def.get("instrument_key"), "index_definition.instrument_key"
        ),
        trading_symbol=_require_nonempty_str(
            raw_idx_def.get("trading_symbol"), "index_definition.trading_symbol"
        ),
        name=_require_nonempty_str(raw_idx_def.get("name"), "index_definition.name"),
        exchange=_require_nonempty_str(raw_idx_def.get("exchange"), "index_definition.exchange"),
        segment=_require_nonempty_str(raw_idx_def.get("segment"), "index_definition.segment"),
        instrument_type=_require_nonempty_str(
            raw_idx_def.get("instrument_type"), "index_definition.instrument_type"
        ),
        exchange_token=(
            str(raw_idx_def["exchange_token"])
            if raw_idx_def.get("exchange_token") is not None
            else None
        ),
        methodology=_require_nonempty_str(
            raw_idx_def.get("methodology"), "index_definition.methodology"
        ),
        launch_date=_parse_iso_date(raw_idx_def.get("launch_date"), "index_definition.launch_date"),
        base_date=_parse_iso_date(raw_idx_def.get("base_date"), "index_definition.base_date"),
        base_value=float(raw_idx_def["base_value"]),
        rebalancing_frequency=_require_nonempty_str(
            raw_idx_def.get("rebalancing_frequency"), "index_definition.rebalancing_frequency"
        ),
        factsheet_source_ref=_require_nonempty_str(
            raw_idx_def.get("factsheet_source_ref"), "index_definition.factsheet_source_ref"
        ),
        dissemination_notes=str(raw_idx_def.get("dissemination_notes", "")),
    )

    bod_ref = payload.get("bod_master_reference")
    if not isinstance(bod_ref, Mapping):
        raise UniverseRegistryError("Registry missing 'bod_master_reference'.")

    raw_spinoffs = payload.get("evidenced_temporary_spinoff_windows", [])
    if not isinstance(raw_spinoffs, list):
        raise UniverseRegistryError("evidenced_temporary_spinoff_windows must be a list.")
    spinoffs: list[SpinoffWindow] = []
    for idx, item in enumerate(raw_spinoffs):
        if not isinstance(item, Mapping):
            raise UniverseRegistryError(f"evidenced_temporary_spinoff_windows[{idx}] not object.")
        srefs = item.get("source_refs")
        if not isinstance(srefs, list) or not all(isinstance(r, str) for r in srefs):
            raise UniverseRegistryError(
                f"evidenced_temporary_spinoff_windows[{idx}].source_refs must be string list."
            )
        spinoffs.append(
            SpinoffWindow(
                security_id=_require_nonempty_str(
                    item.get("security_id"), f"spinoffs[{idx}].security_id"
                ),
                trading_symbol=_require_nonempty_str(
                    item.get("trading_symbol"), f"spinoffs[{idx}].trading_symbol"
                ),
                effective_from=_parse_iso_date(
                    item.get("effective_from"), f"spinoffs[{idx}].effective_from"
                ),
                effective_to=_parse_iso_date(
                    item.get("effective_to"), f"spinoffs[{idx}].effective_to"
                ),
                parent_symbol=_require_nonempty_str(
                    item.get("parent_symbol"), f"spinoffs[{idx}].parent_symbol"
                ),
                source_refs=tuple(srefs),
            )
        )

    raw_periods = payload.get("membership_periods")
    if not isinstance(raw_periods, list) or not raw_periods:
        raise UniverseRegistryError("membership_periods must be a non-empty list.")
    periods: list[MembershipPeriod] = []
    for idx, item in enumerate(raw_periods):
        if not isinstance(item, Mapping):
            raise UniverseRegistryError(f"membership_periods[{idx}] must be an object.")
        lbl = f"membership_periods[{idx}]"
        srefs = item.get("source_refs")
        if not isinstance(srefs, list) or not all(isinstance(r, str) for r in srefs):
            raise UniverseRegistryError(f"{lbl}.source_refs must be a list of strings.")
        hist_syms = item.get("historical_symbols", [])
        if not isinstance(hist_syms, list) or not all(isinstance(s, str) for s in hist_syms):
            raise UniverseRegistryError(f"{lbl}.historical_symbols must be a list of strings.")
        is_spinoff = item.get("is_temporary_spinoff", False)
        if not isinstance(is_spinoff, bool):
            raise UniverseRegistryError(f"{lbl}.is_temporary_spinoff must be a bool.")
        raw_trs = item.get("identity_transitions", [])
        if not isinstance(raw_trs, list):
            raise UniverseRegistryError(f"{lbl}.identity_transitions must be a list.")
        transitions: list[IdentityTransition] = []
        for tidx, tr in enumerate(raw_trs):
            if not isinstance(tr, Mapping):
                raise UniverseRegistryError(f"{lbl}.identity_transitions[{tidx}] must be object.")
            transitions.append(
                IdentityTransition(
                    effective_date=_parse_iso_date(
                        tr.get("effective_date"),
                        f"{lbl}.identity_transitions[{tidx}].effective_date",
                    ),
                    event_type=_require_nonempty_str(
                        tr.get("event_type"), f"{lbl}.identity_transitions[{tidx}].event_type"
                    ),
                    old_symbol=_require_nonempty_str(
                        tr.get("old_symbol"), f"{lbl}.identity_transitions[{tidx}].old_symbol"
                    ),
                    new_symbol=_require_nonempty_str(
                        tr.get("new_symbol"), f"{lbl}.identity_transitions[{tidx}].new_symbol"
                    ),
                    old_name=_require_nonempty_str(
                        tr.get("old_name"), f"{lbl}.identity_transitions[{tidx}].old_name"
                    ),
                    new_name=_require_nonempty_str(
                        tr.get("new_name"), f"{lbl}.identity_transitions[{tidx}].new_name"
                    ),
                    source_ref=_require_nonempty_str(
                        tr.get("source_ref"), f"{lbl}.identity_transitions[{tidx}].source_ref"
                    ),
                )
            )
        raw_key = item.get("instrument_key")
        raw_isin = item.get("isin")
        periods.append(
            MembershipPeriod(
                index_symbol=_require_nonempty_str(item.get("index_symbol"), f"{lbl}.index_symbol"),
                security_id=_require_nonempty_str(item.get("security_id"), f"{lbl}.security_id"),
                trading_symbol=_require_nonempty_str(
                    item.get("trading_symbol"), f"{lbl}.trading_symbol"
                ).upper(),
                historical_symbols=tuple(s.strip().upper() for s in hist_syms),
                company_name=_require_nonempty_str(item.get("company_name"), f"{lbl}.company_name"),
                isin=(raw_isin.strip().upper() if isinstance(raw_isin, str) else None),
                instrument_key=(raw_key.strip() if isinstance(raw_key, str) else None),
                instrument_key_verified_bod_date=_parse_opt_iso_date(
                    item.get("instrument_key_verified_bod_date"),
                    f"{lbl}.instrument_key_verified_bod_date",
                ),
                effective_from=_parse_iso_date(item.get("effective_from"), f"{lbl}.effective_from"),
                effective_to=_parse_opt_iso_date(item.get("effective_to"), f"{lbl}.effective_to"),
                announcement_date=_parse_opt_iso_date(
                    item.get("announcement_date"), f"{lbl}.announcement_date"
                ),
                event_type=_require_nonempty_str(item.get("event_type"), f"{lbl}.event_type"),
                is_temporary_spinoff=is_spinoff,
                trading_listed_from=_parse_opt_iso_date(
                    item.get("trading_listed_from"), f"{lbl}.trading_listed_from"
                ),
                source_refs=tuple(srefs),
                identity_transitions=tuple(transitions),
                evidence_status=_require_nonempty_str(
                    item.get("evidence_status"), f"{lbl}.evidence_status"
                ),
                reason=_require_nonempty_str(item.get("reason"), f"{lbl}.reason"),
                provider_availability=_require_nonempty_str(
                    item.get("provider_availability"), f"{lbl}.provider_availability"
                ),
            )
        )

    prior_sha = payload.get("prior_registry_sha256")
    return Nifty50Registry(
        schema_version=schema_version,
        registry_id=_require_nonempty_str(payload.get("registry_id"), "registry_id"),
        registry_version=_require_nonempty_str(payload.get("registry_version"), "registry_version"),
        prior_registry_sha256=(
            _require_sha256(prior_sha, "prior_registry_sha256") if prior_sha is not None else None
        ),
        registry_sha256=registry_sha256,
        index_symbol=_require_nonempty_str(payload.get("index_symbol"), "index_symbol"),
        coverage_start=_parse_iso_date(payload.get("coverage_start"), "coverage_start"),
        coverage_end=_parse_iso_date(payload.get("coverage_end"), "coverage_end"),
        index_definition=idx_def,
        sources=sources,
        spinoff_windows=tuple(spinoffs),
        membership_periods=tuple(periods),
        starting_snapshot_note=str(payload.get("starting_snapshot_note", "")),
        bod_master_sha256=_require_sha256(bod_ref.get("sha256"), "bod_master_reference.sha256"),
        bod_master_file_name=_require_nonempty_str(
            bod_ref.get("file_name"), "bod_master_reference.file_name"
        ),
        bod_master_snapshot_date=_parse_iso_date(
            bod_ref.get("snapshot_date"), "bod_master_reference.snapshot_date"
        ),
    )
