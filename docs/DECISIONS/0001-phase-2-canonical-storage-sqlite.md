# ADR 0001: Local SQLite Store for Phase 2 Canonical Data Pipeline

- **Status:** Accepted (Phase 2)
- **Date:** 2027-01-01
- **Scope:** Phase 2 canonical candle storage, quarantine records, and ingestion-run audit logs for private single-user NSE cash-equity research.

## Context

`ARCHITECTURE.md` anticipates PostgreSQL (+ TimescaleDB when justified) for a mature multi-workload platform, while explicitly stating:

> Keep the first implementation modular and simple. Do not introduce Kafka, distributed services, deep learning, or complex infrastructure until measured throughput or reliability requires them.

Additionally, under the [Upstox API Usage Policy](../DATA_LICENSE_AND_PROVENANCE.md), Upstox-derived data is strictly limited to the owner's private local research — no multi-user website, shared service, or commercial deployment is permitted.

## Options Compared

| Option | Pros | Cons | Decision |
|---|---|---|---|
| **Local SQLite (`sqlite3`, stdlib)** | Zero external daemon/containers, zero new dependencies, ACID transactions (`BEGIN IMMEDIATE`/`COMMIT`/`ROLLBACK`), DB-enforced `UNIQUE`/`CHECK` constraints, WAL mode, easy single-file backup under gitignored `data/`. | Single-writer concurrency; not intended for multi-user networked deployments or multi-billion-row distributed analytics. | **Selected for Phase 2** |
| **PostgreSQL (+ TimescaleDB)** | Strong multi-writer concurrency, native time-series hypertables, mature RBAC and indexing for large multi-user datasets. | Requires deploying/operating a database server, new driver dependency, auth/network setup, and violates Phase 2 minimalism without measured throughput need. | Deferred until multi-user/licensed-source throughput justifies it |
| **Flat Parquet / CSV files** | Fast columnar reads for analytics. | Weak transactional atomicity, no native DB-level `UNIQUE`/`CHECK` conflict enforcement, awkward row-level quarantine/conflict tracking, adds PyArrow/Pandas dependency. | Rejected as primary source of truth (can be exported later if needed) |

## Decision

1. Implement Phase 2 canonical storage using Python's standard-library **`sqlite3`** (`SQLiteCanonicalStore`) stored locally under gitignored `<data_dir>/canonical/fuzzy_journey.sqlite3` (with `WAL` mode, `synchronous=FULL`, `foreign_keys=ON`, strict `CHECK` and `UNIQUE` constraints, and explicit transactional boundaries).
2. Hide persistence behind a minimal **`CanonicalStore`** `Protocol` in `src/fuzzy_journey/data/storage/base.py` so PostgreSQL can replace SQLite cleanly if a future authorized phase measures concurrent write or dataset-scale requirements that exceed SQLite.
3. Do not introduce TimescaleDB, Kafka, Redis, Dockerized DB services, or cloud infrastructure in Phase 2.

## Consequences

- Zero new runtime dependencies and instant deterministic tests using temporary local SQLite files.
- Reprocessing is guaranteed idempotent at both application and database constraint layers.
- SQLite DB files and WAL/SHM sidecars (`*.sqlite3`, `*.sqlite3-wal`, `*.sqlite3-shm`) are gitignored and remain strictly local under private research terms.
- Migration path to PostgreSQL requires implementing `CanonicalStore` and porting the versioned DDL constraints — no changes to normalization logic or Phase 1 raw artifacts.
