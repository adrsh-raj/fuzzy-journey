# Phase 0 Limitations and Architecture Mapping

## Implemented in Phase 0

- Repository scaffolding (`README.md`, `pyproject.toml`, `uv.lock`, `.python-version`, `.gitignore`, `.env.example`).
- Initial package skeleton under `src/fuzzy_journey/`.
- Zero-runtime-dependency configuration loader with validation, `.env` parsing (no shell expansion), `SecretValue` wrapper, `safe_summary()`, and `SecretRedactingFilter`.
- Unit and integration tests under `tests/unit/` and `tests/integration/`.
- GitHub Actions CI workflow (`.github/workflows/ci.yml`).
- Linux setup and limitations documentation (`docs/`).

## Explicitly Not Implemented (Prohibited in Phase 0)

- No Upstox or Angel One API integration.
- No NSE market-data downloading, scraping, or dataset storage.
- No broker login or live order placement (`FUZZY_JOURNEY_LIVE_TRADING_ENABLED=true` is rejected).
- No trading signals, setup detectors, or strategy logic.
- No technical indicators or feature calculations.
- No ML model training or probability calibration.
- No PostgreSQL / TimescaleDB implementation or database server deployment.
- No backtesting engine, human-review interface, or monitoring outputs.
- No F&O, options, futures, commodities, or crypto support.

All non-config subpackages (`data`, `features`, `signals`, `backtest`, `evaluation`, `human_review`, `reporting`) contain **docstring-only module markers** and provide no functional implementation.

## Mapping Against `ARCHITECTURE.md`

`ARCHITECTURE.md` remains unmodified. The following items from its proposed layout (Section 4) are intentionally deferred until their authorized phases:

| Proposed Path in `ARCHITECTURE.md` | Status in Phase 0 | Planned Phase |
|---|---|---|
| `src/fuzzy_journey/data/{providers,ingestion,validation,storage}/` | Deferred (only `data/__init__.py` exists) | Phases 1–2 |
| `configs/{instruments,strategy}.yaml` | Deferred | Phases 1 & 4 |
| `docs/{DATA_DICTIONARY,DATA_LICENSE_AND_PROVENANCE,BACKTESTING_POLICY}.md` | Deferred | Phases 1–2 & 5 |
| `docs/DECISIONS/` | Deferred | As architecture decisions arise |
| `tests/regression/` | Deferred | Phase 2+ |
| `scripts/`, `reports/` | Deferred | Phase 1+ / runtime output |

## Known Limitations & Unverified Items

- **Python 3.12 not verified:** Only Python `3.11` (`>=3.11,<3.12`) is pinned and verified locally and in CI.
- **Minimal container timezone data:** `load_config` relies on system IANA timezone data for `ZoneInfo("Asia/Kolkata")`. Minimal containers lacking `tzdata` will raise `ConfigurationError`.
- **`.env` parser scope:** `load_env_file` intentionally rejects inline `#` comments, multiline values, and `$VAR` expansion to avoid corrupting secret values or evaluating shell syntax.
- **Secret redaction boundary:** `SecretRedactingFilter` masks configured secret strings in formatted log messages and pre-rendered `exc_text`, but callers must still avoid placing raw secrets directly into custom exception messages or unformatted tracebacks.
- **No `pip` lockfile:** Exact dependency hashes are locked in `uv.lock` (used by CI). Installing via `pip install -e ".[dev]"` resolves compatible version ranges from `pyproject.toml`.
- **Phase 1 not started:** Owner authorization is required before any Phase 1 work begins.
