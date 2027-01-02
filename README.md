# Fuzzy Journey

AI-assisted NSE cash-equity trading intelligence research platform.

> **Phase Status:**  
> - **Phase 0 (Repository Foundation):** Completed and merged into `main` via PR #1 (`ed5d0d8`).  
> - **Phase 1 (Data-Source and Instrument Foundation):** Completed and merged into `main` via PR #3 (`8fa9ab5fcef06249f7ab8aaec72c9932bc26b34a`).  
> - **Phase 2 (Canonical Data Pipeline):** Completed and merged into `main` (`8737a5219521bb009772d85a7bc4a46d78295460`, PR #4; local SQLite behind `CanonicalStore`).  
> - **Phase 3 / 3.1 (Technical Feature Engine & Integrity Remediation):** Completed and merged into `main` via PR #5 (`d82563ad`); Issue #6 closed.  
> - **Audit remediation & Phase 3.5 Data Truth Gate (PR #8):** Open Draft on `fix/e2e-audit-hardening`; not merged and not approved for downstream backtesting. Code/unit/E2E engineering checks pass (`ENGINEERING_IMPLEMENTATION: PASS`), while external evidence gates remain open (`DATA_TRUTH_GATE: BLOCKED` — see [docs/PHASE_3_5_CLOSEOUT.md](docs/PHASE_3_5_CLOSEOUT.md)).
> - **Phases 4–8:** Not authorized / not started.
>
> Research only. **No live order execution, trading signals, backtesting, ML models, or deployed PostgreSQL server exist in this repository.** [`ARCHITECTURE.md`](ARCHITECTURE.md) is the architecture authority.

## Technology Stack

- **Python:** `3.11` (`requires-python = ">=3.11,<3.12"`, pinned in `.python-version`)
- **Packaging & Lockfile:** `pyproject.toml` (`hatchling`) + `uv.lock`
- **Runtime Dependencies:** `httpx` (pinned HTTPS client with timeouts/mock transport), `pyyaml` (watchlist config)
- **Canonical Storage:** Local standard-library `sqlite3` behind the PostgreSQL-replaceable `CanonicalStore` protocol (see ADR 0001)
- **Feature Engine:** Pure Python 3.11 stdlib only (no Pandas, NumPy, or TA-Lib)
- **Initial Provider:** Upstox API v3 (private research only; historical 5-minute OHLCV + public BOD NSE instrument JSON)
- **Testing:** `pytest` (unit + mocked HTTP integration tests; no live credentials in CI)
- **Linting & Formatting:** `ruff`
- **Type Checking:** `mypy` (strict mode)
- **CI:** GitHub Actions (`.github/workflows/ci.yml`)

## Quickstart (Linux)

```bash
# Install locked dependencies (including dev tools) with uv
uv sync --frozen --extra dev

# Optional: copy safe placeholders to a local gitignored .env (auto-loaded by the CLI)
cp .env.example .env && chmod 600 .env

# Run quality checks (no credentials or network required)
uv run --no-sync ruff check src tests scripts
uv run --no-sync ruff format --check src tests scripts
uv run --no-sync mypy src tests scripts
uv run --no-sync pytest
```

### Phase 1 Data Commands

```bash
# 1. Public BOD NSE instrument master fetch + watchlist resolution (no token needed)
uv run --no-sync python scripts/fetch_sample_history.py --instruments-only

# 2. Local-only authenticated 5m smoke test (auto-loads ./.env when present;
#    OS env vars override .env; output defaults to FUZZY_JOURNEY_DATA_DIR)
uv run --no-sync python scripts/fetch_sample_history.py \
  --symbol RELIANCE --interval 5m --from-date 2026-12-01 --to-date 2026-12-10 --smoke-test

# 3. Phase 2 offline canonical normalization into local SQLite (no token needed)
uv run --no-sync python scripts/normalize_canonical.py \
  --manifest data/manifests/historical_upstox_NSE_EQ_INE002A01018_5m_2026-12-01_2026-12-10.json \
  --data-dir data --dry-run

# 4. Offline chunked backfill plan preview (zero network calls, zero token needed)
uv run --no-sync python scripts/backfill_history.py \
  --instrument-key NSE_EQ|INE002A01018 --from-date 2026-10-01 --to-date 2026-12-31 --dry-run

# 5. Offline completeness evaluation against a versioned calendar snapshot (JSON + CSV)
uv run --no-sync python scripts/report_completeness.py \
  --instrument-key NSE_EQ|INE002A01018 --from-date 2027-10-28 --to-date 2027-10-30 \
  --db-path data/canonical/fuzzy_journey.sqlite3 \
  --calendar-snapshot configs/calendars/nse_eq_calendar_2027_v1_partial.json \
  --output-json data/manifests/completeness_sample.json \
  --output-csv data/manifests/completeness_sample.csv
```

See:
- [docs/SETUP.md](docs/SETUP.md) — Linux setup, `.env` auto-loading, token export, smoke test
- [docs/UPSTOX_INTEGRATION.md](docs/UPSTOX_INTEGRATION.md) — pinned Upstox V3 contract, Analytics Token, `Retry-After` policy
- [docs/SOURCE_EVIDENCE_REGISTER.md](docs/SOURCE_EVIDENCE_REGISTER.md) — primary Upstox & NSE source URLs, SHA-256 digests, documented vs unresolved gaps
- [docs/DATA_DICTIONARY.md](docs/DATA_DICTIONARY.md) — Phase 1 raw, Phase 2 canonical, backfill, completeness, calendar, and corporate-action schemas
- [docs/DECISIONS/0001-phase-2-canonical-storage-sqlite.md](docs/DECISIONS/0001-phase-2-canonical-storage-sqlite.md) — SQLite storage ADR
- [docs/DECISIONS/0002-manifest-authenticity-and-data-truth-controls.md](docs/DECISIONS/0002-manifest-authenticity-and-data-truth-controls.md) — manifest authenticity threat model ADR
- [docs/FEATURE_ENGINE.md](docs/FEATURE_ENGINE.md) — Phase 3 pure-Python causal feature formulas (`v1.5`), F8/F9 decomposition, price-basis gate, warm-up, and no-lookahead guarantees
- [docs/PHASE_3_5_CLOSEOUT.md](docs/PHASE_3_5_CLOSEOUT.md) — Phase 3.5 Data Truth Gate closeout report (`ENGINEERING_IMPLEMENTATION: PASS`, `DATA_TRUTH_GATE: BLOCKED`)
- [docs/PHASE_3_5_EXECUTION_CHECKPOINT.md](docs/PHASE_3_5_EXECUTION_CHECKPOINT.md) — durable Phase 3.5 resume checkpoint
- [docs/DATA_LICENSE_AND_PROVENANCE.md](docs/DATA_LICENSE_AND_PROVENANCE.md) — Upstox private-use-only constraint and redistribution ban
- [docs/LIMITATIONS.md](docs/LIMITATIONS.md) — current boundaries and deferred Phase 4–8 scope

## Security & Data Policy

- Upstox API origins are strictly pinned (`https://api.upstox.com`; official BOD JSON URLs only). Bearer tokens are never sent to arbitrary hosts or across redirects.
- Both standard access tokens and read-only Analytics Tokens are supported (`FUZZY_JOURNEY_UPSTOX_ACCESS_TOKEN`, `UPSTOX_ACCESS_TOKEN`, `FUZZY_JOURNEY_UPSTOX_ANALYTICS_TOKEN`, `UPSTOX_ANALYTICS_TOKEN`) with conflict detection; API key/secret vars are never treated as Bearer tokens.
- Per the [Upstox API Usage Policy](https://upstox.com/developer/api-documentation/api-usage-policy/), market data is strictly for the account holder's private research and local storage — **not** for websites, multi-user apps, public paper-trading platforms, or redistribution.
- Local market data is stored strictly under gitignored `<data_dir>/raw/upstox/{instruments,historical}/` and `<data_dir>/manifests/`. Never commit `.env`, real tokens, or raw market data.
- `FUZZY_JOURNEY_LIVE_TRADING_ENABLED=true` and `FUZZY_JOURNEY_ENV=live` are rejected at configuration load time.
