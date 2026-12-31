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

Parsed from official Upstox `NSE.json.gz` (or `complete.json.gz`) filtered to `exchange == "NSE"`, `segment == "NSE_EQ"`, `instrument_type == "EQ"`:

| Field | Type | Required | Description |
|---|---|---|---|
| `trading_symbol` | string | Yes | Exchange trading symbol (e.g., `RELIANCE`) |
| `name` | string | Yes | Full company name |
| `isin` | string | Yes | International Securities Identification Number |
| `instrument_key` | string | Yes | **Primary identifier** matching `NSE_EQ|<ISIN>`, verified against filtered master |
| `exchange` | string | Yes | Always `"NSE"` |
| `segment` | string | Yes | Always `"NSE_EQ"` |
| `instrument_type` | string | Yes | Always `"EQ"` |
| `tick_size` | float \| null | No | Minimum price increment when present |
| `lot_size` | int \| null | No | Minimum lot size when present |
| `exchange_token` | string \| null | No | Descriptive metadata only; **never** used as permanent identity |
| `source` | string | Yes | Official Upstox download URL |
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

Regular NSE cash-equity continuous session is `09:15`–`15:30` IST; for 5-minute bar-start timestamps, valid regular slots are `09:15` through `15:25` IST (75 bars per full trading day). Bars outside the regular session (or on weekends/holidays) are **rejected** unless explicitly covered by `ExchangeCalendar.special_sessions`.

## 4. Provenance Manifest (`<data_dir>/manifests/*.json`)

| Field | Type | Description |
|---|---|---|
| `provider` | string | `"upstox"` |
| `api_version` | string | `"v3"` |
| `endpoint_identifier` | string | URL template or official instrument URL (never contains tokens) |
| `instrument_key` | string \| null | Verified Upstox `NSE_EQ|<ISIN>` key for historical fetches |
| `symbol` | string \| null | Resolved trading symbol when provided |
| `interval` | string \| null | `"5m"` for historical fetches |
| `from_date` / `to_date` | string \| null | Requested inclusive `YYYY-MM-DD` bounds |
| `retrieved_at_utc` | string | UTC ISO 8601 retrieval timestamp |
| `exchange_timezone` | string | `"Asia/Kolkata"` |
| `record_count` | int | Parsed record count (`filtered NSE EQ` for instruments; raw candle count for history) |
| `sha256` | string | Lowercase hex SHA256 digest of verbatim raw bytes |
| `schema_version` | string | `"1.0"` |
| `corporate_action_adjustment_status` | string | `"unconfirmed"` |
| `provenance` | string | Source description and private-research usage note |
| `raw_file_path` | string | Path relative to selected `output_dir` |

## 5. Validation Report (`<data_dir>/manifests/*.validation.json`)

| Field | Type | Description |
|---|---|---|
| `is_valid` | bool | `True` only when zero `error`-severity issues exist |
| `total_records` | int | Total parsed rows (`0` triggers `NO_DATA` error) |
| `accepted_records` | int | `total_records - rejected_records` (excludes invalid AND all duplicate rows) |
| `rejected_records` | int | Count of unique rows with any row-level error or timestamp collision |
| `received_order` | string | `"empty"`, `"ascending"`, `"descending"`, or `"unsorted"` |
| `received_chronological` | bool | Whether raw order was ascending/non-decreasing |
| `sorted_for_validation` | bool | `True` only when a copy was sorted from descending order (raw bytes untouched) |
| `coverage_status` | string | `"NO_DATA"`, `"NOT_ASSESSED"` (calendar incomplete or dates absent), `"COMPLETE"`, or `"INCOMPLETE"` |
| `requested_from_date` / `requested_to_date` | string \| null | Requested inclusive date window |
| `observed_trading_dates` | list[str] | Sorted dates containing at least one valid on-grid session bar |
| `missing_trading_dates` | list[str] | Expected trading dates (or absent weekdays when calendar is unverified) with zero valid bars |
| `duplicate_timestamps` | list[str] | Colliding timestamps (all colliding rows excluded from `accepted_records`) |
| `off_grid_timestamps` | list[str] | Timestamps failing 5-minute grid alignment |
| `outside_session_timestamps` | list[str] | Timestamps outside regular/configured special session bounds (rejected as errors) |
| `expected_missing_intervals` | list[str] | Missing 5-minute slots inside observed trading days (never auto-filled) |
| `issues` | list[object] | Structured `{severity, code, index, timestamp, message}` findings |

Key error codes: `NO_DATA`, `INVALID_TIMESTAMP_TYPE`, `MISSING_TIMEZONE`, `UNEXPECTED_TIMEZONE`, `OFF_INTERVAL_BOUNDARY`, `OUTSIDE_REGULAR_SESSION`, `INVALID_PRICE`, `HIGH_BELOW_OPEN_CLOSE`, `LOW_ABOVE_OPEN_CLOSE`, `HIGH_BELOW_LOW`, `INVALID_VOLUME`, `INVALID_OPEN_INTEREST`, `NOT_CHRONOLOGICAL`, `DUPLICATE_TIMESTAMP`, `MISSING_TRADING_DAY`.

Key warning codes: `MISSING_INTRADAY_INTERVALS`, `MISSING_OR_UNVERIFIED_TRADING_DAY` (emitted with `coverage_status="NOT_ASSESSED"` when no authoritative exchange calendar is supplied).
