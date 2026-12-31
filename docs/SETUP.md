# Linux Setup Guide (Phase 0)

## Prerequisites

- **Linux** (tested on Kali/Debian-based x86_64)
- **Python 3.11** (this repository pins `>=3.11,<3.12`; Python 3.12 is not verified)
- **Git**
- **`uv`** (recommended for exact lockfile reproduction from `uv.lock`)

## 1. Clone and Select Branch

```bash
git clone https://github.com/adrsh-raj/fuzzy-journey.git
cd fuzzy-journey
git switch feat/phase-0-foundation
```

## 2. Install Dependencies

### Recommended: locked install with `uv`

```bash
uv sync --frozen --extra dev
```

This creates `.venv/` using Python 3.11, installs the exact locked versions from `uv.lock`, and installs `fuzzy-journey` in editable mode.

### Alternative: standard `venv` + `pip`

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

Note: `pip` resolves ranges from `pyproject.toml` rather than reading `uv.lock`. Use `uv sync --frozen --extra dev` for exact locked versions.

## 3. Environment Configuration (Optional in Phase 0)

Copy the placeholder template to a local, gitignored `.env` file:

```bash
cp .env.example .env
```

Phase 0 makes no network, broker, or database calls. The configuration loader validates:

- `FUZZY_JOURNEY_ENV` (required): `development`, `research`, `paper`, or `test`
- `FUZZY_JOURNEY_DATA_DIR` (required): path for future licensed market data (not created in Phase 0)
- `FUZZY_JOURNEY_REPORTS_DIR` (optional, default `./reports`)
- `FUZZY_JOURNEY_LOG_LEVEL` (optional, default `INFO`): `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`
- `FUZZY_JOURNEY_TIMEZONE` (optional, default `Asia/Kolkata`): any valid IANA timezone
- `FUZZY_JOURNEY_BAR_INTERVAL` (optional, default `5m`): only `5m` is accepted in Phase 0
- `FUZZY_JOURNEY_LIVE_TRADING_ENABLED` (optional, default `false`): must remain `false`
- Optional secret placeholders (leave empty in Phase 0): `FUZZY_JOURNEY_MARKET_DATA_API_KEY`, `FUZZY_JOURNEY_MARKET_DATA_API_SECRET`, `FUZZY_JOURNEY_DATABASE_URL`

## 4. Run Checks and Tests

With `uv`:

```bash
uv run --no-sync ruff check src tests
uv run --no-sync ruff format --check src tests
uv run --no-sync mypy src tests
uv run --no-sync pytest
```

With an activated `.venv`:

```bash
ruff check src tests
ruff format --check src tests
mypy src tests
pytest
```

### Basic Package Import Check (Outside Repository Root)

```bash
PYTHON_BIN="$PWD/.venv/bin/python"
(
  cd /tmp
  "$PYTHON_BIN" -c '
import importlib
for name in (
    "fuzzy_journey",
    "fuzzy_journey.config",
    "fuzzy_journey.data",
    "fuzzy_journey.features",
    "fuzzy_journey.signals",
    "fuzzy_journey.backtest",
    "fuzzy_journey.evaluation",
    "fuzzy_journey.human_review",
    "fuzzy_journey.reporting",
):
    importlib.import_module(name)
print("ok")
'
)
```

## 5. Troubleshooting

- **`ZoneInfoNotFoundError` for `Asia/Kolkata`:** Minimal Linux containers without system timezone data may lack `/usr/share/zoneinfo`. Install the OS `tzdata` package or add Python's `tzdata` package in a future phase if targeting slim containers.
- **Wrong Python version selected:** Confirm `python3.11 --version` prints `3.11.x` and `.python-version` contains `3.11`.
