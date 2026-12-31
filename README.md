# Fuzzy Journey

AI-assisted NSE cash-equity trading intelligence research platform.

> **Status: Phase 0 — Repository Foundation Only.**  
> No broker integration, market-data ingestion, trading signals, ML models, database server, or live order execution exists in this repository. `ARCHITECTURE.md` is the architecture authority, and **Phase 1 has not started**.

## Technology Stack (Phase 0)

- **Python:** `3.11` (`requires-python = ">=3.11,<3.12"`, pinned in `.python-version`)
- **Packaging & Lockfile:** `pyproject.toml` (`hatchling`) + `uv.lock`
- **Runtime Dependencies:** None (standard library only in Phase 0)
- **Testing:** `pytest`
- **Linting & Formatting:** `ruff`
- **Type Checking:** `mypy` (strict mode)
- **CI:** GitHub Actions (`.github/workflows/ci.yml`)

## Quickstart (Linux)

```bash
# Install locked dependencies (including dev tools) with uv
uv sync --frozen --extra dev

# Optional: copy safe placeholders to a local .env (never commit .env)
cp .env.example .env

# Run quality checks
uv run --no-sync ruff check src tests
uv run --no-sync ruff format --check src tests
uv run --no-sync mypy src tests
uv run --no-sync pytest
```

See [docs/SETUP.md](docs/SETUP.md) for full Linux setup instructions (including a standard `python3.11 -m venv` + `pip` fallback) and [docs/LIMITATIONS.md](docs/LIMITATIONS.md) for current boundaries and `ARCHITECTURE.md` layout mapping.

## Project Structure (Phase 0)

```text
.
├── ARCHITECTURE.md                  # Architecture authority and phase gates
├── README.md
├── pyproject.toml                   # Package metadata and tool configuration
├── uv.lock                          # Locked dependency versions and hashes
├── .python-version                  # Pinned Python 3.11
├── .env.example                     # Placeholder-only environment template
├── .gitignore
├── .github/workflows/ci.yml         # Lint, format, mypy, pytest, import checks
├── docs/
│   ├── SETUP.md                     # Linux setup, installation, test execution
│   └── LIMITATIONS.md               # Phase 0 boundaries and layout mapping
├── src/fuzzy_journey/
│   ├── __init__.py                  # Version and Phase 0 marker
│   ├── py.typed                     # PEP 561 typing marker
│   ├── config/                      # Safe env loading, validation, secret redaction
│   ├── data/                        # Placeholder only (Phases 1–2)
│   ├── features/                    # Placeholder only (Phase 3)
│   ├── signals/                     # Placeholder only (Phase 4)
│   ├── backtest/                    # Placeholder only (Phase 5)
│   ├── evaluation/                  # Placeholder only (Phases 5–6)
│   ├── human_review/                # Placeholder only (Phase 6)
│   └── reporting/                   # Placeholder only (Phases 5–7)
└── tests/
    ├── unit/                        # Import and config unit tests
    └── integration/                 # .env.example, subprocess import, logging tests
```

## Configuration & Security

- Configuration loads from environment variables and an optional `.env` file via `fuzzy_journey.config.load_config`.
- Required variables: `FUZZY_JOURNEY_ENV` (`development`, `research`, `paper`, or `test`) and `FUZZY_JOURNEY_DATA_DIR`.
- Safety lock: `FUZZY_JOURNEY_LIVE_TRADING_ENABLED` defaults to `false`; setting it to `true` raises `ConfigurationError`.
- Optional secret fields (`FUZZY_JOURNEY_MARKET_DATA_API_KEY`, `FUZZY_JOURNEY_MARKET_DATA_API_SECRET`, `FUZZY_JOURNEY_DATABASE_URL`) are wrapped in `SecretValue`, never appear in `repr()`, `str()`, or `safe_summary()`, and are masked by `SecretRedactingFilter`.
- Never commit `.env`, API credentials, tokens, or downloaded licensed market data.

## Current Scope

Only **Phase 0 (repository foundation)** is authorized and implemented. Any Phase 1 work (market-data provider integration, instrument mapping, or data fetching) requires explicit owner authorization.
