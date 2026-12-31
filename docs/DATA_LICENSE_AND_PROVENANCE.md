# Data License and Provenance Policy (Phase 1)

## Upstox API Terms Summary

Based on Upstox's published developer API usage terms (reviewed 2026-12-31):

- **Private personal research:** Allowed without a separate exchange vendor license, within published API rate limits.
- **Local storage and retention:** Permitted strictly for the account holder's private use (backtesting, research, analysis).
- **Redistribution prohibited:** Upstox market data (raw or normalized) must **not** be committed to public repositories, redistributed to third parties, or displayed on public/multi-user apps, whether free or paid.

Verify your own current Upstox agreement and entitlements before expanding data usage beyond private Phase 1 samples.

## Repository Rules

1. **Never commit raw market data:** `/data/`, `/datasets/`, and `/reports/` are gitignored at the repository root.
2. **Preserve raw responses verbatim:** Downloaded instrument archives go to `data/raw/upstox/instruments/`; historical JSON responses go to `data/raw/upstox/historical/`.
3. **Manifest every artifact:** Every raw fetch produces a paired manifest under `data/manifests/` containing provider, API version, endpoint identifier, instrument key/symbol, interval, date range, UTC retrieval timestamp, exchange timezone, record count, SHA256 checksum, schema version, corporate-action adjustment status, and provenance.
4. **Zero secrets in artifacts:** Authorization headers, bearer tokens, API keys, and account identifiers must never be written to raw files, manifests, validation reports, logs, or Git.

## Corporate-Action Adjustment Status

- **Current recorded value:** `unconfirmed`.
- Phase 1 has not yet compared raw `/v3/historical-candle` series across known split, bonus, or dividend ex-dates. Do not assume adjusted or unadjusted pricing for backtests until confirmed during authorized future phases.

## Watchlist Provenance

- `configs/instruments.yaml` holds a provisional 10-symbol NSE cash-equity starter research watchlist.
- Symbols are resolved at runtime against the official Upstox BOD NSE JSON (`NSE.json.gz`). No ISINs or `instrument_key` values are hardcoded.
