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
chmod 600 .env
```

`scripts/fetch_sample_history.py` **automatically loads `./.env` when present** (unless `--env-file <path>` is explicitly passed). OS environment variables always override values in `.env`. A missing `.env` does **not** break CI or shell-configured runs.

Key Phase 1 variables:

- `FUZZY_JOURNEY_ENV` (required for historical fetches): `development`, `research`, `paper`, or `test`
- `FUZZY_JOURNEY_DATA_DIR` (required for historical fetches): output root directory used automatically unless overridden by `--output-dir`
- `FUZZY_JOURNEY_BAR_INTERVAL` (optional, default `5m`): only `5m` is accepted in Phase 1
- `FUZZY_JOURNEY_TIMEZONE` (optional, default `Asia/Kolkata`)
- `FUZZY_JOURNEY_LIVE_TRADING_ENABLED` (optional, default `false`): must remain `false`
- `FUZZY_JOURNEY_UPSTOX_BASE_URL` (optional, default & **strictly pinned** to `https://api.upstox.com`)
- `FUZZY_JOURNEY_UPSTOX_INSTRUMENTS_URL` (optional, pinned to official Upstox `NSE.json.gz` or `complete.json.gz`)
- Bearer token (optional for tests/`--instruments-only`; **required** for Historical Candle V3 fetches). Set **only one** value across aliases (conflicts raise `ConfigurationError`):
  1. `FUZZY_JOURNEY_UPSTOX_ACCESS_TOKEN`
  2. `UPSTOX_ACCESS_TOKEN`
  3. `FUZZY_JOURNEY_UPSTOX_ANALYTICS_TOKEN` (read-only, 1-year validity)
  4. `UPSTOX_ANALYTICS_TOKEN` (read-only, 1-year validity)

API key/secret variables are **not** Bearer tokens. Never commit `.env`, real tokens, or files under `data/`.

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

Output directory resolution: explicit `--output-dir` > `FUZZY_JOURNEY_DATA_DIR` > `./data` fallback (public `--instruments-only` only when required app config vars are unset).

### Authenticated 5m Historical Smoke Test (Local Only)

Safely export your token in your own terminal without echoing it (never paste tokens into chat or commit them):

```bash
# Option 1: export read-only Analytics Token (no echo)
read -rsp "Paste Upstox Analytics Token: " UPSTOX_ANALYTICS_TOKEN && echo && export UPSTOX_ANALYTICS_TOKEN

# Option 2: store in local gitignored .env (chmod 600 .env); CLI auto-loads ./.env
#   FUZZY_JOURNEY_ENV=research
#   FUZZY_JOURNEY_DATA_DIR=./data
#   UPSTOX_ANALYTICS_TOKEN=<your-token>

uv run --no-sync python scripts/fetch_sample_history.py \
  --symbol RELIANCE \
  --interval 5m \
  --from-date 2026-12-01 \
  --to-date 2026-12-10 \
  --smoke-test
```

Direct `--instrument-key` is also supported, **but** is still validated against the official `NSE_EQ`/`EQ`/`NSE` instrument master (non-equity, unknown, and malformed keys are rejected).

The command prints HTTP status, total and per-session-class record counts (`continuous`, `closing_auction`, `unclassified_extended`), `cas_eligible` status, `historical_cas_eligibility_status`, `session_classification_version`, `session_schedule_ids`, `coverage_status`, `output_dir_source`, `token_source` (variable name only), `source_commit_sha`, SHA256 checksum, and file paths—never Authorization headers or tokens.

## 6. Troubleshooting

- **Missing token (`status: NOT_VERIFIED`):** Stops before any HTTP call and lists expected env var names and visible matching names (never values).
- **Conflicting tokens:** Raised when two aliases hold different non-empty values; unset the stale alias.
- **Empty sample (`NO_DATA`):** HTTP `200` with `candles: []` is saved verbatim for audit, fails validation, and exits with code `1`.
- **Malformed `.env`:** Fails loudly (exit `2`) without printing raw line contents.
- **`ZoneInfoNotFoundError` for `Asia/Kolkata`:** Minimal Linux containers without system timezone data require OS `tzdata`.
- **Upstox HTTP `401` / `403` / `429`:** `401`/`403` stop immediately. `429` honors RFC 9110 `Retry-After` (never retries early; stops with `RateLimitError` if requested delay exceeds the ceiling).
