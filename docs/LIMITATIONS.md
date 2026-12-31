# Phase 1 Limitations and Scope Mapping

## Current Phase Status

- **Phase 0 (Repository Foundation):** Completed and merged into `main` via PR #1 (`ed5d0d8`).
- **Phase 1 (Data-Source and Instrument Foundation):** In remediation review on PR #3 (`feat/phase-1-upstox-data-foundation`).
- **Phases 2–8:** Not started; require separate owner authorization.

## Implemented in Phase 1

- Extended `AppConfig` with pinned official Upstox HTTPS origins, `upstox_access_token` (`SecretValue`) supporting access-token and read-only Analytics Token aliases with conflict detection, `upstox_token_source` (name only), and `discover_credential_env_vars()` (names and presence booleans only).
- Added `configs/instruments.yaml` (provisional 10-symbol NSE cash-equity watchlist, zero hardcoded ISINs/keys).
- Implemented `src/fuzzy_journey/data/`:
  - `models.py` (immutable records for instruments, candles, provider metadata, manifests).
  - `instruments/` (bounded gzip JSON parsing, strict `NSE_EQ`/`EQ`/`NSE` filtering, `NSE_EQ|<ISIN>` format validation, unique symbol and key resolution).
  - `providers/` (`MarketDataProvider` protocol and read-only `UpstoxProvider` with pinned `https://api.upstox.com` origin, pinned official BOD URLs, master-verified NSE EQ requests, `follow_redirects=False`, timeouts, immediate `401`/`403` stop, strict RFC 9110 `Retry-After` handling with no early retry, redacted errors).
  - `validation/` (empty `NO_DATA` rejection, regular-session rejection with explicit `ExchangeCalendar.special_sessions`, duplicate exclusion from `accepted_records`, requested-range whole-day gap detection with honest `NOT_ASSESSED` coverage when calendar is incomplete).
  - `ingestion/` (atomic raw persistence verbatim, SHA256 checksums, manifests, validation report JSON).
- Added `scripts/fetch_sample_history.py` (auto-loads `./.env` when present, respects `FUZZY_JOURNEY_DATA_DIR`, enforces master verification on direct `--instrument-key`, supports public `--instruments-only` and local-only `--smoke-test`).
- Added unit and mocked HTTP integration tests (no live credentials in CI).
- Added `docs/UPSTOX_INTEGRATION.md`, `docs/DATA_DICTIONARY.md`, and `docs/DATA_LICENSE_AND_PROVENANCE.md`.

## Explicitly Not Implemented (Prohibited in Phase 1)

- No feature engine (RSI, EMA, MACD, ATR, VWAP).
- No signal engine or BUY/SELL recommendations.
- No ML/deep-learning/RL models or strategy optimization.
- No backtesting engine or human-review interface.
- No PostgreSQL / TimescaleDB or Phase 2 canonical pipeline.
- No WebSocket live streaming, historical order-book reconstruction, or OAuth login/token refresh.
- No live order placement, automated trading, F&O, or commodities.

Packages `features`, `signals`, `backtest`, `evaluation`, `human_review`, and `reporting` remain **docstring-only placeholders**.

## Known Limitations & Unverified Items

- **Upstox private-use-only constraint:** Per the official [Upstox API Usage Policy](https://upstox.com/developer/api-documentation/api-usage-policy/), Upstox data is strictly for the account holder's private research and local storage. It cannot power public/multi-user websites, apps, educational products, or paper-trading platforms, and cannot be redistributed.
- **Live authenticated Historical Candle V3 fetch:** `NOT VERIFIED` until a valid Upstox access token or Analytics Token is present in the terminal running the smoke test.
- **Corporate-action adjustment policy:** Recorded as `unconfirmed` until empirically checked against known split/bonus ex-dates.
- **Exchange holiday calendar:** Phase 1 does not bundle an official NSE holiday/special-session calendar. Without an authoritative `ExchangeCalendar`, range coverage is reported as `NOT_ASSESSED` rather than falsely claiming completeness.
- **Timestamp bar-convention:** Regular NSE session checks assume bar-start timestamps (`09:15`–`15:25` IST for 5m bars).
- **Descending provider ordering:** When Upstox returns candles newest-first, raw bytes remain untouched verbatim while a sorted copy is validated with `received_order="descending"` and `sorted_for_validation=True` recorded explicitly.
- **Direct `--instrument-key` fetch latency:** Triggers a fresh BOD instrument master fetch unless a pre-fetched catalog is passed via the Python API.
- **Python 3.12:** NOT VERIFIED (only Python `3.11` is pinned and tested).
- **Minimal container timezone data:** `ZoneInfo("Asia/Kolkata")` depends on OS `tzdata`.
- **GitHub Actions Node.js 20 annotation:** `actions/checkout@v4`, `actions/setup-python@v5`, and `astral-sh/setup-uv@v5` emit a non-blocking Node.js 20 deprecation notice on GitHub runners.
- **Deferred `ARCHITECTURE.md` paths:** `src/fuzzy_journey/data/storage/`, `configs/strategy.yaml`, `docs/BACKTESTING_POLICY.md`, `docs/DECISIONS/`, `tests/regression/`, and `reports/` remain deferred until their authorized phases.
