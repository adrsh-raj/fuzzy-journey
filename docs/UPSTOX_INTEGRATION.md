# Upstox API Integration (Phase 1)

## Verified Official Contract

Reference documentation:
- Historical Candle Data V3: <https://upstox.com/developer/api-documentation/v3/get-historical-candle-data/>
- Analytics Token (read-only, 1-year validity): <https://upstox.com/developer/api-documentation/analytics-token/>
- BOD Instruments: <https://upstox.com/developer/api-documentation/instruments/>
- API Usage Policy: <https://upstox.com/developer/api-documentation/api-usage-policy/>

### 1. Public BOD Instrument Master

- **Allowed official URLs (pinned):**
  - `https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz` (default)
  - `https://assets.upstox.com/market-quote/instruments/exchange/complete.json.gz`
- Alternate hosts, HTTP, userinfo, explicit ports, query strings, and fragments are rejected in both `load_config()` and `UpstoxProvider.__init__()`.
- **Format:** Gzip-compressed JSON array (preferred over CSV; 100 MiB decompression safety cap).
- **Filter applied in Phase 1:** `segment == "NSE_EQ"`, `instrument_type == "EQ"`, `exchange == "NSE"`.
- **Primary identity:** `instrument_key` matching `NSE_EQ|<ISIN>` AND verified present in the filtered master (prefix alone is insufficient because debt/ETF rows also share `NSE_EQ|`). `exchange_token` is descriptive metadata only.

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

## Corporate-Action Adjustment Status

**Status: `unconfirmed`.** Phase 1 has not empirically verified `/v3/historical-candle` adjustments against known split/bonus ex-dates. Every manifest records `corporate_action_adjustment_status: "unconfirmed"`.

## Local Smoke Test (Never Run in CI)

```bash
# Auto-loads ./.env if present; OS env vars override .env; uses FUZZY_JOURNEY_DATA_DIR.
uv run --no-sync python scripts/fetch_sample_history.py \
  --symbol RELIANCE --interval 5m --from-date 2026-12-01 --to-date 2026-12-10 --smoke-test
```

Phase 1 performs **no** OAuth login, **no** token generation/refresh, **no** WebSocket streaming, and **no** order placement. Upstox market data is for private personal research only (see [DATA_LICENSE_AND_PROVENANCE.md](DATA_LICENSE_AND_PROVENANCE.md)).
