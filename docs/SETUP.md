# Linux Setup Guide (Phase 1)

## Prerequisites

- **Linux** (tested on Kali/Debian-based x86_64)
- **Python 3.11** (this repository pins `>=3.11,<3.12`; Python 3.12 is not verified)
- **Git**
- **`uv`** (recommended for exact lockfile reproduction from `uv.lock`)

## 1. Clone and Select Branch

```bash
git clone https://github.com/adrsh-raj/fuzzy-journey.git
cd fuzzy-journey
git switch feat/phase-1-upstox-data-foundation
```

## 2. Install Dependencies

### Recommended: locked install with `uv`

```bash
uv sync --frozen --extra dev
```

Installs runtime dependencies (`httpx`, `pyyaml`), dev tools (`ruff`, `mypy`, `pytest`, `types-PyYAML`), and `fuzzy-journey` in editable mode using exact hashes from `uv.lock`.

### Alternative: standard `venv` + `pip`

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

Note: `pip` resolves compatible ranges from `pyproject.toml` rather than reading `uv.lock`.

## 3. Environment Configuration

Copy the placeholder template to a local, gitignored `.env` file (or export variables directly in your shell):

```bash
cp .env.example .env
```

Key Phase 1 variables:

- `FUZZY_JOURNEY_ENV` (required): `development`, `research`, `paper`, or `test`
- `FUZZY_JOURNEY_DATA_DIR` (required): local gitignored output directory (default `./data`)
- `FUZZY_JOURNEY_BAR_INTERVAL` (optional, default `5m`): only `5m` is accepted in Phase 1
- `FUZZY_JOURNEY_TIMEZONE` (optional, default `Asia/Kolkata`)
- `FUZZY_JOURNEY_LIVE_TRADING_ENABLED` (optional, default `false`): must remain `false`
- `FUZZY_JOURNEY_UPSTOX_BASE_URL` (optional, default `https://api.upstox.com`; HTTPS required)
- `FUZZY_JOURNEY_UPSTOX_INSTRUMENTS_URL` (optional, default `https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz`; HTTPS required)
- `FUZZY_JOURNEY_UPSTOX_ACCESS_TOKEN` or `UPSTOX_ACCESS_TOKEN` (optional for tests/instruments-only; **required** for local Historical Candle V3 fetches). Note: API key/secret variables are **not** bearer access tokens.

Never commit `.env`, real tokens, or files under `data/`.

## 4. Run Local Quality Checks (No Credentials Needed)

```bash
uv run --no-sync ruff check src tests scripts
uv run --no-sync ruff format --check src tests scripts
uv run --no-sync mypy src tests scripts
uv run --no-sync pytest -v
```

## 5. Run Phase 1 Data Commands Locally

### Public BOD Instrument Master (Unauthenticated)

```bash
uv run --no-sync python scripts/fetch_sample_history.py --instruments-only
```

Writes raw gzip JSON under `data/raw/upstox/instruments/` and a SHA256 manifest under `data/manifests/`, then prints resolution status for every symbol in `configs/instruments.yaml`.

### Authenticated 5m Historical Smoke Test (Local Only)

Requires `FUZZY_JOURNEY_UPSTOX_ACCESS_TOKEN` or `UPSTOX_ACCESS_TOKEN` in your local environment (or local `.env`):

```bash
export FUZZY_JOURNEY_ENV=research
export FUZZY_JOURNEY_DATA_DIR=./data
# Ensure UPSTOX_ACCESS_TOKEN or FUZZY_JOURNEY_UPSTOX_ACCESS_TOKEN is already set locally

uv run --no-sync python scripts/fetch_sample_history.py \
  --symbol RELIANCE \
  --interval 5m \
  --from-date 2026-12-01 \
  --to-date 2026-12-10 \
  --smoke-test
```

The command prints HTTP status, record count, validation summary, SHA256 checksum, and output file paths—never Authorization headers or bearer tokens.

## 6. Troubleshooting

- **Missing access token (`status: NOT_VERIFIED`):** The CLI stops before making any HTTP call and lists only matching env var names (never values). Export a valid OAuth bearer token into `FUZZY_JOURNEY_UPSTOX_ACCESS_TOKEN` or `UPSTOX_ACCESS_TOKEN` in the terminal running the command.
- **`ZoneInfoNotFoundError` for `Asia/Kolkata`:** Minimal Linux containers without system timezone data require OS `tzdata`.
- **Upstox HTTP `401` / `403`:** `401` indicates an expired/invalid bearer token; `403` indicates insufficient API entitlement. Phase 1 stops immediately without retrying or running OAuth login/refresh.
