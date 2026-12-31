# Fuzzy Journey

AI-assisted NSE cash-equity trading intelligence research platform.

> **Phase Status:**  
> - **Phase 0 (Repository Foundation):** Completed and merged into `main` via PR #1 (`ed5d0d8`).  
> - **Phase 1 (Data-Source and Instrument Foundation):** Authorized / In progress.  
> - **Phases 2–8:** Not started (require separate owner authorization).  
>
> Research only. **No live order execution, trading signals, ML models, or database server exist in this repository.** [`ARCHITECTURE.md`](ARCHITECTURE.md) is the architecture authority.

## Technology Stack (Phase 1)

- **Python:** `3.11` (`requires-python = ">=3.11,<3.12"`, pinned in `.python-version`)
- **Packaging & Lockfile:** `pyproject.toml` (`hatchling`) + `uv.lock`
- **Runtime Dependencies:** `httpx` (HTTP client with timeouts/mock transport), `pyyaml` (watchlist config)
- **Initial Provider:** Upstox API v3 (historical 5-minute OHLCV + public BOD NSE instrument JSON)
- **Testing:** `pytest` (unit + mocked HTTP integration tests; no live credentials in CI)
- **Linting & Formatting:** `ruff`
- **Type Checking:** `mypy` (strict mode)
- **CI:** GitHub Actions (`.github/workflows/ci.yml`)

## Quickstart (Linux)

```bash
# Install locked dependencies (including dev tools) with uv
uv sync --frozen --extra dev

# Optional: copy safe placeholders to a local .env (never commit .env)
cp .env.example .env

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

# 2. Local-only authenticated 5m smoke test (requires local UPSTOX_ACCESS_TOKEN or
#    FUZZY_JOURNEY_UPSTOX_ACCESS_TOKEN; never prints tokens or headers)
uv run --no-sync python scripts/fetch_sample_history.py \
  --symbol RELIANCE --interval 5m --from-date 2026-12-01 --to-date 2026-12-10 --smoke-test
```

See:
- [docs/SETUP.md](docs/SETUP.md) — Linux setup, installation, test execution, local smoke test
- [docs/UPSTOX_INTEGRATION.md](docs/UPSTOX_INTEGRATION.md) — verified Upstox V3 contract, rate limits, error handling
- [docs/DATA_DICTIONARY.md](docs/DATA_DICTIONARY.md) — instrument, candle, manifest, and validation schemas
- [docs/DATA_LICENSE_AND_PROVENANCE.md](docs/DATA_LICENSE_AND_PROVENANCE.md) — licensing, retention, redistribution limits, adjustment status
- [docs/LIMITATIONS.md](docs/LIMITATIONS.md) — current boundaries and deferred Phase 2–8 scope

## Project Structure (Phase 1)

```text
.
├── ARCHITECTURE.md                       # Architecture authority and phase gates
├── README.md
├── pyproject.toml                        # Package metadata and tool configuration
├── uv.lock                               # Locked dependency versions and hashes
├── .python-version                       # Pinned Python 3.11
├── .env.example                          # Placeholder-only environment template
├── .gitignore                            # Root-anchored; ignores /data/, .env, secrets
├── .github/workflows/ci.yml              # Lint, format, mypy, pytest, wheel import checks
├── configs/
│   └── instruments.yaml                  # Provisional editable NSE cash-equity watchlist
├── scripts/
│   └── fetch_sample_history.py           # Controlled Phase 1 acquisition & smoke-test CLI
├── docs/
│   ├── SETUP.md
│   ├── UPSTOX_INTEGRATION.md
│   ├── DATA_DICTIONARY.md
│   ├── DATA_LICENSE_AND_PROVENANCE.md
│   └── LIMITATIONS.md
├── src/fuzzy_journey/
│   ├── __init__.py                       # Version and Phase 1 marker
│   ├── py.typed                          # PEP 561 typing marker
│   ├── config/                           # Env loading, validation, SecretValue redaction
│   ├── data/
│   │   ├── models.py                     # Immutable instrument, candle, manifest models
│   │   ├── providers/                    # MarketDataProvider protocol + UpstoxProvider
│   │   ├── instruments/                  # BOD JSON parsing, watchlist, unique resolution
│   │   ├── validation/                   # 12-check candle validator + holiday-aware gaps
│   │   └── ingestion/                    # Atomic raw persistence, SHA256, manifests
│   ├── features/                         # Placeholder only (Phase 3)
│   ├── signals/                          # Placeholder only (Phase 4)
│   ├── backtest/                         # Placeholder only (Phase 5)
│   ├── evaluation/                       # Placeholder only (Phases 5-6)
│   ├── human_review/                     # Placeholder only (Phase 6)
│   └── reporting/                        # Placeholder only (Phases 5-7)
└── tests/
    ├── unit/                             # Config, imports, instruments, provider, validation, ingestion
    └── integration/                      # .env.example, mocked Upstox end-to-end flow, logging
```

## Security & Data Policy

- Local market data is stored strictly under gitignored `data/raw/upstox/{instruments,historical}/` and `data/manifests/`. Never commit downloaded market data.
- Credentials are read from local environment variables (`FUZZY_JOURNEY_UPSTOX_ACCESS_TOKEN` or `UPSTOX_ACCESS_TOKEN`), wrapped in `SecretValue`, never logged or included in manifests/errors, and never required in CI.
- `FUZZY_JOURNEY_LIVE_TRADING_ENABLED=true` and `FUZZY_JOURNEY_ENV=live` are rejected at configuration load time.
