# Phase 1 Limitations and Scope Mapping

## Current Phase Status

- **Phase 0 (Repository Foundation):** Completed and merged into `main` via PR #1 (`ed5d0d8`).
- **Phase 1 (Data-Source and Instrument Foundation):** Authorized / In progress.
- **Phases 2–8:** Not started; require separate owner authorization.

## Implemented in Phase 1

- Extended `AppConfig` with `upstox_access_token` (`SecretValue`), HTTPS-validated Upstox endpoints, and `discover_credential_env_vars()` (names and presence booleans only).
- Added `configs/instruments.yaml` (provisional 10-symbol NSE cash-equity watchlist, zero hardcoded ISINs/keys).
- Implemented `src/fuzzy_journey/data/`:
  - `models.py` (immutable records for instruments, candles, provider metadata, manifests).
  - `instruments/` (bounded gzip JSON parsing, strict `NSE_EQ`/`EQ`/`NSE` filtering, watchlist loader, unique symbol resolution).
  - `providers/` (`MarketDataProvider` protocol and read-only `UpstoxProvider` with V3 contract validation, timeouts, `follow_redirects=False`, bounded `429`/`5xx` retries, immediate `401`/`403` stop, redacted errors).
  - `validation/` (12-check candle validator, weekend/holiday-aware intraday gap reporting, no auto-fill, no silent drop).
  - `ingestion/` (atomic raw persistence, SHA256 checksums, manifests, validation report JSON).
- Added `scripts/fetch_sample_history.py` (supports public `--instruments-only` and local-only `--smoke-test`).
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

- **Live authenticated Historical Candle V3 fetch:** Depends on a local bearer token (`FUZZY_JOURNEY_UPSTOX_ACCESS_TOKEN` or `UPSTOX_ACCESS_TOKEN`). When unavailable, authenticated acceptance gates remain `NOT VERIFIED`.
- **Corporate-action adjustment policy:** Recorded as `unconfirmed` until empirically checked against known split/bonus ex-dates.
- **Exchange holiday calendar:** `validate_candles()` accepts an explicit `holidays: frozenset[date]` argument, but Phase 1 does not bundle an official NSE holiday calendar. Unconfigured holidays or partial sessions (e.g., Muhurat trading) may appear as `MISSING_INTRADAY_INTERVALS` warnings if a date contains partial bars.
- **Timestamp bar-convention:** Regular NSE session checks assume bar-start timestamps (`09:15`–`15:25` IST for 5m bars), matching Upstox's documented example.
- **Descending provider ordering:** If Upstox returns candles newest-first, raw bytes are preserved verbatim while a sorted copy is validated with `received_order="descending"` and `sorted_for_validation=True` recorded explicitly.
- **Python 3.12:** NOT VERIFIED (only Python `3.11` is pinned and tested).
- **Minimal container timezone data:** `ZoneInfo("Asia/Kolkata")` depends on OS `tzdata`.
- **GitHub Actions Node.js 20 annotation:** `actions/checkout@v4`, `actions/setup-python@v5`, and `astral-sh/setup-uv@v5` emit a non-blocking Node.js 20 deprecation notice on GitHub runners.
- **Deferred `ARCHITECTURE.md` paths:** `src/fuzzy_journey/data/storage/`, `configs/strategy.yaml`, `docs/BACKTESTING_POLICY.md`, `docs/DECISIONS/`, `tests/regression/`, and `reports/` remain deferred until their authorized phases.
