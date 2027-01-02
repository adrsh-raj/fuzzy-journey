# Upstox API Integration (Phase 1)

## Verified Official Contract

Reference documentation:
- Historical Candle Data V3: <https://upstox.com/developer/api-documentation/v3/get-historical-candle-data/>
- Analytics Token (read-only, 1-year validity): <https://upstox.com/developer/api-documentation/analytics-token/>
- BOD Instruments: <https://upstox.com/developer/api-documentation/instruments/>
- Closing Auction Session (`cas_eligible` BOD field): <https://upstox.com/developer/api-documentation/announcements/closing-auction-session/>
- Revised Market Timings (effective `2026-12-07`): <https://upstox.com/announcements/revised-timings/>
- NSE Circular `NSE/CMTR/77355` (6-Nov-2026, primary archive zip): <https://nsearchives.nseindia.com/content/circulars/CMTR77355.zip> (`sha256=a14a7c6e32c7d08fd86aa94a96687a9dce1ee118d136c9d1455af0fd0b47bfb4`; inner `CMTR77355.pdf` `sha256=436f67ad210501b2500fee99425bc6c15f88e159bf8591ee88b956c50906a5df`; Annexure B CAS 2.0 FAQ `sha256=b0f9ac15a0c1f0f0f7550e90203d140f276bfd63ee383f4406bb3dd608329aad`)
- API Usage Policy: <https://upstox.com/developer/api-documentation/api-usage-policy/>

### 1. Public BOD Instrument Master

- **Allowed official URLs (pinned):**
  - `https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz` (default)
  - `https://assets.upstox.com/market-quote/instruments/exchange/complete.json.gz`
- Alternate hosts, HTTP, userinfo, explicit ports, query strings, and fragments are rejected in both `load_config()` and `UpstoxProvider.__init__()`.
- **Format:** Gzip-compressed JSON array (preferred over CSV; 100 MiB decompression safety cap).
- **Filter applied in Phase 1:** `segment == "NSE_EQ"`, `instrument_type == "EQ"`, `exchange == "NSE"`.
- **Dynamic CAS eligibility:** Upstox publishes `cas_eligible` dynamically on the BOD JSON and explicitly recommends reading it rather than hardcoding a static symbol list. Phase 1 parses `cas_eligible` strictly as tri-state (`True`/`False` when JSON boolean, `None` when absent/null/malformed, accompanied by `cas_eligible_status`). In the `2026-12-31` `NSE.json.gz` snapshot (`2,845` NSE EQ rows), `225` rows set `cas_eligible: true` and `2,620` omitted the field (never coerced to `false`).
- **Primary identity:** `instrument_key` matching `NSE_EQ|<ISIN>` AND verified present in the filtered master (prefix alone is insufficient because debt/ETF rows also share `NSE_EQ|`). `exchange_token` is descriptive metadata only.

### 1b. Closing Auction Session (CAS) Date-Effective Schedule (`v2.0`)

Key effective dates (per [Upstox CAS announcement](https://upstox.com/developer/api-documentation/announcements/closing-auction-session/), [Upstox revised timings](https://upstox.com/announcements/revised-timings/), and NSE Circular `NSE/CMTR/77355`):

- **Pre-CAS era through `2026-08-02` (`nse_eq_pre_cas_v2`):** CAS did not exist. All NSE cash equities traded `09:15–15:30 IST` (`09:15..15:25` 5m bar-start slots, `NOT_APPLICABLE`).
- **Confirmed non-CAS equities from `2026-08-03` (`nse_eq_non_cas_v2`):** Continuous trading `09:15–15:30 IST` (`09:15..15:25`).
- **Confirmed CAS-eligible equities `2026-08-03`–`2026-12-06` (`nse_eq_cas_2026_08_03_to_2026_12_06_v2`):** Continuous trading until `15:15 IST` (`09:15..15:10`, 72 bars); CAS `15:15–15:35 IST` (`15:15..15:30`, 4 bar-start slots).
- **Confirmed CAS-eligible equities from `2026-12-07` (`nse_eq_cas_from_2026_12_07_v2`):** Continuous trading until `15:30 IST` (`09:15..15:25`, 75 bars); CAS `15:30–15:40 IST` (`15:30..15:35`, 2 bar-start slots).
- **Unconfirmed historical eligibility from `2026-08-03` (`nse_eq_unconfirmed_cas_*_v2`):** A current BOD `cas_eligible` snapshot proves eligibility only for its own `downloaded_at` date — **not** for past dates. Without date-specific confirmation, only the guaranteed-continuous window is classified as `continuous`; the differing window (`15:15..15:30` before `2026-12-07`, `15:30..15:35` from `2026-12-07`) is held in `unclassified_extended` (`ambiguous_cas_window_timestamps`, `UNCONFIRMED_CAS_WINDOW_NOT_ASSESSED`) rather than asserted as confirmed `continuous` or `closing_auction`.

**Observed sample note (no speculation):** In local `RELIANCE` and `INFY` `2026-12-01..2026-12-10` V3 responses (`608` bars each, newest-first):
- On `2026-12-01..2026-12-04` (`75` bars/day ending at `15:25`, no `15:30` bar), `15:15` and `15:20` carried `volume=0` and flat OHLC matching `15:10` close, while `15:25` carried high volume and a price move.
- On `2026-12-07..2026-12-10` (`77` bars/day ending at `15:35`), `15:15..15:25` traded actively, `15:30` carried `volume=0` and flat OHLC matching `15:25` close, and `15:35` carried high volume on Dec 7, 9, and 10 — **except on `2026-12-08`, when both `RELIANCE` and `INFY` carried `volume=0` and flat OHLC on both `15:30` and `15:35`**.
- The cause of these zero-volume bars and the absence of `15:30` on Dec 1–4 are not documented by the API response metadata and remain **unconfirmed**.

### 2. Historical Candle Data V3

- **Origin (strictly pinned):** `https://api.upstox.com` (rejects HTTP, alternate hosts, userinfo, explicit ports, paths, query strings, and fragments in both `load_config()` and direct `UpstoxProvider` construction).
- **Endpoint template:**
  `GET /v3/historical-candle/{instrument_key}/{unit}/{interval}/{to_date}/{from_date}`
- **Phase 1 parameters:** `unit = "minutes"`, `interval = "5"` (`5m` only).
- **URL encoding:** `instrument_key` is encoded with `urllib.parse.quote(instrument_key, safe="")` (`|` becomes `%7C`).
- **Date format:** `YYYY-MM-DD` (`to_date` precedes `from_date` in the path).
- **Data availability:** Minute and hour historical data starts **January 2022**.
- **Maximum retrieval window:** For 1–15 minute intervals, maximum **1 month** per request (`to_date < add_one_calendar_month(from_date)` enforced).
- **Rate limits (documented):** `50` req/s, `500` req/min, `2,000` req/30 min.

### 3. Authentication & Bearer Token Aliases

`Authorization: Bearer <TOKEN>` is sent **only** to pinned `https://api.upstox.com`. Redirects are disabled (`follow_redirects=False`).

Upstox supports both standard OAuth access tokens and read-only **Analytics Tokens** (valid 1 year, no static IP needed for read-only market data). Supported env var aliases in deterministic precedence order:

1. `FUZZY_JOURNEY_UPSTOX_ACCESS_TOKEN`
2. `UPSTOX_ACCESS_TOKEN`
3. `FUZZY_JOURNEY_UPSTOX_ANALYTICS_TOKEN`
4. `UPSTOX_ANALYTICS_TOKEN`

- **Conflict rule:** If multiple aliases are set to *different* non-empty values, `load_config()` raises `ConfigurationError` naming **only** the conflicting variable names (never values).
- **No aliasing of API key/secret:** `FUZZY_JOURNEY_MARKET_DATA_API_KEY` and `FUZZY_JOURNEY_MARKET_DATA_API_SECRET` are **not** Bearer tokens.
- `safe_summary()` exposes only `upstox_access_token_configured` (bool) and `upstox_token_source` (var name or `null`).

### 4. Response Payload Schema

```json
{
  "status": "success",
  "data": {
    "candles": [
      ["2025-01-02T09:15:00+05:30", 150.25, 151.5, 149.8, 151.1, 45230]
    ]
  }
}
```

Index mapping: `0=timestamp (ISO 8601)`, `1=open`, `2=high`, `3=low`, `4=close`, `5=volume`, optional `6=open_interest`. Empty `candles: []` responses are preserved verbatim on disk and rejected with `NO_DATA` validation error.

## Error Handling & Strict `Retry-After` Policy

| HTTP Status / Condition | Behavior | Retries |
|---|---|---|
| `200` | Parse JSON strictly; preserve raw bytes verbatim | — |
| `401` | Raise `AuthenticationError`; stop immediately | `0` |
| `403` | Raise `PermissionDeniedError`; stop immediately | `0` |
| `429` | Parse `Retry-After` as **delta-seconds** or **HTTP-date** (RFC 9110). **Never retry earlier than requested.** If delay exceeds `max_retry_after_seconds` (default `60s`), stop immediately with `RateLimitError` (no sleep, no early retry). Invalid/negative headers fall back to exponential backoff. | Bounded (`max_retries=3`) |
| `5xx` / transport error | Exponential backoff (`backoff_base * 2**attempt`) | Bounded (`max_retries=3`) |
| Other `4xx` | Extract safe `errors[].errorCode` / `message` (redacted), raise `ProviderContractError` | `0` |

## Corporate-Action Adjustment Status & Primary-Source Audit Gaps

**Status: `unconfirmed`.** Direct inspection of official Upstox HTML docs on `2027-01-01T17:16:27Z` (see [SOURCE_EVIDENCE_REGISTER.md](SOURCE_EVIDENCE_REGISTER.md)) confirmed:

- **`/v3/historical-candle` (`d4011e3af89f...`):** Explicitly documents `to_date` as **inclusive**, `candle[0]` as **bar start time**, `1 month` max range for 1–15m intervals, Jan 2022+ availability, and `50/s`, `500/min`, `2,000/30 min` rate limits. It contains **zero** mentions of `corporate`, `adjust`, `dividend`, `bonus`, `revise`, `republish`, `ascending`, `descending`, `omit`, `missing`, `empty`, `zero`, or `pagination`.
- **`/v2/fundamentals/:isin/corporate-actions` (`e782f95109a9...`):** Returns event metadata only (`name`, `expiry_date`, `amount`, `ratio`, `event_details`); contains **zero** mentions of historical-candle adjustment factors or policies. **Live probe (`2027-01-02`):** returned `2026`-only recent events across the 10 watchlist ISINs (e.g., `KOTAKBANK` `1:5` Split `2026-01-14`; omitted `RELIANCE` Oct 2024 `1:1` bonus and `HDFCBANK` Aug 2025 `1:1` bonus) — **not** a complete historical register.
- **HTTP `Content-Encoding: gzip` handling (Phase 3.5 fix):** Upstox V3 returns `Content-Encoding: gzip` on full 1-month payloads. `UpstoxProvider._request_with_retries()` strips `content-encoding` and `content-length` after streaming decompression so `httpx.Response` never double-decodes plain JSON into `DecodingError`.
- **BOD `tick_size` (`901dee4f61ef...`):** Described only as *"The minimum price movement of the equity"* with example `5.0` (matching local `NSE_2026-12-31.json.gz` values `1.0`–`500.0`, e.g., `RELIANCE=10.0`, `HDFCBANK=5.0`). No unit (`rupees`/`paise`) is stated, so `tick_size_unit_status` remains `"unconfirmed"` and implicit unit conversion/rounding is refused.
- Every raw manifest continues to record `corporate_action_adjustment_status: "unconfirmed"`.

## Local Smoke Test (Never Run in CI)

```bash
# Auto-loads ./.env if present; OS env vars override .env; uses FUZZY_JOURNEY_DATA_DIR.
uv run --no-sync python scripts/fetch_sample_history.py \
  --symbol RELIANCE --interval 5m --from-date 2026-12-01 --to-date 2026-12-10 --smoke-test
```

Phase 1 performs **no** OAuth login, **no** token generation/refresh, **no** WebSocket streaming, and **no** order placement. Upstox market data is for private personal research only (see [DATA_LICENSE_AND_PROVENANCE.md](DATA_LICENSE_AND_PROVENANCE.md)).
