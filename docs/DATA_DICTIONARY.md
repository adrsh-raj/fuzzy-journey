# Data Dictionary (Phase 1)

Covers raw and parsed Phase 1 artifacts only. Canonical Phase 2 storage schemas (e.g., PostgreSQL/TimescaleDB tables) are not yet defined or implemented.

## 1. Watchlist Config (`configs/instruments.yaml`)

| Field | Type | Notes |
|---|---|---|
| `schema_version` | string | `"1.0"` |
| `status` | string | `"provisional_starter_watchlist"` |
| `exchange` | string | Must be `"NSE"` |
| `segment` | string | Must be `"NSE_EQ"` |
| `instrument_type` | string | Must be `"EQ"` |
| `default_interval` | string | `"5m"` |
| `symbols` | list[string] | Unique NSE cash-equity trading symbols; resolved dynamically (no hardcoded ISINs/keys) |

## 2. Instrument Record (`InstrumentRecord`)

Parsed from `NSE.json.gz` filtered to `exchange == "NSE"`, `segment == "NSE_EQ"`, `instrument_type == "EQ"`:

| Field | Type | Required | Description |
|---|---|---|---|
| `trading_symbol` | string | Yes | Exchange trading symbol (e.g., `RELIANCE`) |
| `name` | string | Yes | Full company name |
| `isin` | string | Yes | International Securities Identification Number |
| `instrument_key` | string | Yes | **Primary identifier** used in Upstox API paths (`NSE_EQ\|INE...`) |
| `exchange` | string | Yes | Always `"NSE"` |
| `segment` | string | Yes | Always `"NSE_EQ"` |
| `instrument_type` | string | Yes | Always `"EQ"` |
| `tick_size` | float \| null | No | Minimum price increment when present |
| `lot_size` | int \| null | No | Minimum lot size when present |
| `exchange_token` | string \| null | No | Descriptive metadata only; **never** used as permanent identity |
| `source` | string | Yes | Exact download URL |
| `downloaded_at` | string | Yes | Retrieval UTC ISO 8601 timestamp |

## 3. Historical Candle (`CandleRecord`)

Parsed from Upstox V3 `data.candles` rows:

| Field | Index | Type | Description |
|---|---|---|---|
| `timestamp` | `0` | tz-aware datetime | Bar start timestamp (expected offset `+05:30`, `Asia/Kolkata`) |
| `open` | `1` | float | Opening price (must be finite and `> 0`) |
| `high` | `2` | float | Highest price (`>= max(open, close)` and `>= low`) |
| `low` | `3` | float | Lowest price (`<= min(open, close)`) |
| `close` | `4` | float | Closing price (must be finite and `> 0`) |
| `volume` | `5` | int | Traded volume (`>= 0`, `bool` rejected) |
| `open_interest` | `6` (optional) | int \| null | Open interest when returned (`>= 0` if present) |

Regular NSE cash-equity continuous session is `09:15`–`15:30` IST; for 5-minute bar-start timestamps, valid regular slots are `09:15` through `15:25` IST (75 bars per full trading day).

## 4. Provenance Manifest (`data/manifests/*.json`)

| Field | Type | Description |
|---|---|---|
| `provider` | string | `"upstox"` |
| `api_version` | string | `"v3"` |
| `endpoint_identifier` | string | URL template or public instrument URL (never contains tokens) |
| `instrument_key` | string \| null | Upstox `instrument_key` for historical fetches |
| `symbol` | string \| null | Resolved trading symbol when provided |
| `interval` | string \| null | `"5m"` for historical fetches |
| `from_date` / `to_date` | string \| null | Requested inclusive `YYYY-MM-DD` bounds |
| `retrieved_at_utc` | string | UTC ISO 8601 retrieval timestamp |
| `exchange_timezone` | string | `"Asia/Kolkata"` |
| `record_count` | int | Number of parsed records (filtered NSE EQ count for instruments; candle count for history) |
| `sha256` | string | Lowercase hex SHA256 digest of verbatim raw bytes |
| `schema_version` | string | `"1.0"` |
| `corporate_action_adjustment_status` | string | `"unconfirmed"` |
| `provenance` | string | Source description and private-research usage note |
| `raw_file_path` | string | Path relative to `output_dir` |

## 5. Validation Report (`data/manifests/*.validation.json`)

Contains `is_valid`, `total_records`, `accepted_records`, `rejected_records`, `received_order` (`empty`/`ascending`/`descending`/`unsorted`), `received_chronological`, `sorted_for_validation`, `duplicate_timestamps`, `off_grid_timestamps`, `outside_session_timestamps`, `expected_missing_intervals`, and structured `issues[]` (`severity`, `code`, `index`, `timestamp`, `message`).

Missing intervals exclude weekends (Saturday/Sunday) and explicitly supplied holiday dates, and are **never auto-filled**. Corrupt rows are reported, **never silently discarded**.
