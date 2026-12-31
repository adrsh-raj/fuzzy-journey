# Upstox API Integration (Phase 1)

## Verified Official Contract

Reference documentation:
- Historical Candle Data V3: `https://upstox.com/developer/api-documentation/v3/get-historical-candle-data/`
- BOD Instruments: `https://upstox.com/developer/api-documentation/instruments/`

### 1. Public BOD Instrument Master

- **URL:** `https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz`
- **Method:** `GET` (public CDN asset; no Bearer token required)
- **Format:** Gzip-compressed JSON array (preferred over CSV)
- **Filter applied in Phase 1:** `segment == "NSE_EQ"`, `instrument_type == "EQ"`, `exchange == "NSE"`
- **Primary identity:** `instrument_key` (e.g., `NSE_EQ|INE...`). `exchange_token` is retained only as descriptive metadata, never as permanent identity.

### 2. Historical Candle Data V3

- **Base URL:** `https://api.upstox.com` (HTTPS enforced)
- **Endpoint template:**
  `GET /v3/historical-candle/{instrument_key}/{unit}/{interval}/{to_date}/{from_date}`
- **Phase 1 parameters:** `unit = "minutes"`, `interval = "5"` (for `5m` bars only)
- **URL encoding:** `instrument_key` is encoded with `urllib.parse.quote(instrument_key, safe="")` so `|` becomes `%7C`.
- **Date format:** `YYYY-MM-DD` (note `to_date` precedes `from_date` in the path).
- **Authentication:** `Authorization: Bearer <ACCESS_TOKEN>` (read from `FUZZY_JOURNEY_UPSTOX_ACCESS_TOKEN` or `UPSTOX_ACCESS_TOKEN` via `SecretValue`). API key and secret are **not** interchangeable with an OAuth access token.
- **Data availability:** Minute and hour historical data starts **January 2022**.
- **Maximum retrieval window:** For 1–15 minute intervals, maximum **1 month** per request. `UpstoxProvider` enforces `to_date < add_one_calendar_month(from_date)` strictly.
- **Rate limits (documented):**
  - `50` requests / second
  - `500` requests / minute
  - `2,000` requests / 30 minutes

### 3. Response Payload Schema

```json
{
  "status": "success",
  "data": {
    "candles": [
      [
        "2025-01-02T09:15:00+05:30",
        150.25,
        151.5,
        149.8,
        151.1,
        45230
      ]
    ]
  }
}
```

Index mapping: `0=timestamp (ISO 8601)`, `1=open`, `2=high`, `3=low`, `4=close`, `5=volume`, optional `6=open_interest`.

## Error Handling & Retry Policy

| HTTP Status / Condition | Behavior | Retries |
|---|---|---|
| `200` | Parse JSON strictly; preserve raw bytes verbatim | — |
| `401` | Raise `AuthenticationError`; stop immediately | `0` |
| `403` | Raise `PermissionDeniedError`; stop immediately | `0` |
| `429` | Respect numeric `Retry-After` (capped at `60s`), else exponential backoff | Bounded (`max_retries=3`) |
| `5xx` / transport error | Exponential backoff (`backoff_base * 2**attempt`) | Bounded (`max_retries=3`) |
| Other `4xx` | Extract safe `errors[].errorCode` / `message` (redacted), raise `ProviderContractError` | `0` |

Redirects are disabled (`follow_redirects=False`) so `Authorization` headers cannot follow redirects to unexpected hosts.

## Corporate-Action Adjustment Status

**Status: `unconfirmed`.** While broker APIs often serve split/bonus-adjusted historical series (and Upstox separately exposes corporate actions under Fundamentals), Phase 1 has **not** empirically verified `/v3/historical-candle` adjustments against known split/bonus ex-dates. Every manifest therefore records `corporate_action_adjustment_status: "unconfirmed"`.

## Local Smoke Test (Never Run in CI)

```bash
uv run --no-sync python scripts/fetch_sample_history.py \
  --symbol RELIANCE --interval 5m --from-date 2026-12-01 --to-date 2026-12-10 --smoke-test
```

Phase 1 performs **no** OAuth login, **no** token generation/refresh, **no** WebSocket streaming, and **no** order placement.
