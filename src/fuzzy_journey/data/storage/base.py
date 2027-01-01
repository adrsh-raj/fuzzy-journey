"""Modular storage protocol for canonical candles, quarantine evidence, and run logs."""

from __future__ import annotations

from typing import Protocol

from fuzzy_journey.data.canonical.models import (
    CanonicalCandle,
    IngestionRunSummary,
    NormalizationBatch,
    QuarantineRecord,
)


class CanonicalStore(Protocol):
    """Backend-agnostic storage contract (SQLite default; PostgreSQL-replaceable)."""

    def ingest_batch(
        self,
        batch: NormalizationBatch,
        *,
        dry_run: bool = False,
        source_commit_sha: str | None = None,
    ) -> IngestionRunSummary:
        """Persist one normalized batch atomically and idempotently (no-op on dry-run)."""

    def fetch_canonical_candles(
        self,
        *,
        instrument_key: str | None = None,
        session_class: str | None = None,
        normalization_version: str | None = None,
    ) -> tuple[CanonicalCandle, ...]:
        """Return stored canonical candles matching optional filters, sorted deterministically."""

    def fetch_quarantine_records(
        self,
        *,
        instrument_key: str | None = None,
        outcome: str | None = None,
        normalization_version: str | None = None,
    ) -> tuple[QuarantineRecord, ...]:
        """Return stored quarantine and source-conflict records."""

    def fetch_ingestion_runs(self) -> tuple[IngestionRunSummary, ...]:
        """Return recorded ingestion runs ordered by ingestion timestamp and run ID."""

    def close(self) -> None:
        """Release any underlying database handle."""
