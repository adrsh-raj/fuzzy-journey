# Data License and Provenance Policy (Phase 1)

## Upstox API Usage Policy (Architectural Constraint)

Official policy: <https://upstox.com/developer/api-documentation/api-usage-policy/> (directly retrieved `2027-01-02T06:05:49Z`, `sha256=cc7d7cbc01ae0e3f3091f25f41945f83563597540bafe3da374c97b2f8321d9d`; see [SOURCE_EVIDENCE_REGISTER.md](SOURCE_EVIDENCE_REGISTER.md)).

This policy is an **architectural constraint**, not merely a documentation note:

- **Private personal research is allowed:** You may fetch historical, intraday, and live market data strictly for your own private analysis, backtesting, and research within published API rate limits.
- **Local private storage is allowed:** Raw and normalized market data may be stored locally solely for the account holder's private use.
- **Website, app, and platform display is prohibited:** Upstox market data **cannot** be shown, streamed, or surfaced to other users on any website, mobile/desktop app, or multi-user platform — whether free or paid.
- **Redistribution is prohibited:** Raw or processed Upstox market data **cannot** be redistributed, sold, white-labeled, or committed to public repositories under any arrangement.
- **Educational and paper-trading products are prohibited:** You cannot build an educational or paper-trading product that displays Upstox market data to end users.
- **Not approved for commercial multi-user products:** Do **not** treat Upstox as an approved data source for any commercial or multi-user deployment of Fuzzy Journey. A multi-user product requires separate exchange-authorized market-data licensing.

Verify your current Upstox agreement and entitlements before expanding usage beyond private Phase 1 research samples.

## Repository Secrecy & Raw-Data Rules

1. **Never commit raw market data:** `/data/`, `/datasets/`, and `/reports/` are gitignored at the repository root.
2. **Preserve raw responses verbatim:** Downloaded instrument archives go to `<data_dir>/raw/upstox/instruments/`; historical JSON responses go to `<data_dir>/raw/upstox/historical/`.
3. **Manifest every artifact:** Every raw fetch produces a paired manifest under `<data_dir>/manifests/` containing provider, API version, endpoint identifier, instrument key/symbol, interval, date range, UTC retrieval timestamp, exchange timezone, record count, SHA256 checksum, schema version, corporate-action adjustment status, and provenance.
4. **Zero secrets in artifacts:** Authorization headers, bearer tokens, analytics tokens, API keys, and account identifiers must never be written to raw files, manifests, validation reports, logs, or Git.

## Corporate-Action Adjustment Status

- **Current recorded value:** `unconfirmed`.
- Phase 1 has not empirically compared raw `/v3/historical-candle` series across known split, bonus, or dividend ex-dates. Do not assume adjusted or unadjusted pricing for backtests until verified in an authorized future phase.

## Watchlist Provenance

- `configs/instruments.yaml` holds a provisional 10-symbol NSE cash-equity starter research watchlist.
- Every symbol and direct `--instrument-key` is verified at runtime against the official Upstox BOD NSE JSON (`NSE.json.gz`). No ISINs or `instrument_key` values are hardcoded.
