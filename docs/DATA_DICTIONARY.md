# Data Dictionary (Phase 1 and Phase 2)

Covers Phase 1 raw/parsed artifacts and Phase 2 canonical SQLite storage, provenance, and validation contracts. PostgreSQL/TimescaleDB deployment is not implemented.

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
| `tick_size` | float \| null | No | Raw provider value; unit semantics (rupees vs paise) are unconfirmed in Upstox docs (official example shows `5.0` for `JOCIL`; local `2026-12-31` snapshot shows `1.0`–`500.0`). Never implicitly convert or round |
| `tick_size_unit_status` | string | Yes | `"unconfirmed"` (default) or `"verified"`; `require_verified_tick_size_unit()` fails closed while `"unconfirmed"` |
| `lot_size` | int \| null | No | Minimum lot size when present |
| `exchange_token` | string \| null | No | Descriptive metadata only; **never** used as permanent identity |
| `source` | string | Yes | Official Upstox download URL |
| `downloaded_at` | string | Yes | Retrieval UTC ISO 8601 timestamp |
| `cas_eligible` | bool \| null | No | Tri-state Closing Auction Session flag parsed strictly from BOD JSON (`True`/`False` only if JSON boolean; `None` if absent/null/malformed). Never inferred from symbol names or F&O lists |
| `cas_eligible_status` | string | Yes | `"eligible"`, `"not_eligible"`, `"missing"`, or `"malformed"` |

Observed in Upstox `NSE.json.gz` snapshot dated `2026-12-31` (`2,845` `NSE_EQ`/`EQ`/`NSE` records): `225` records carried `cas_eligible: true` and `2,620` omitted the field (parsed as `None` / `"missing"`, **not** `false`).

## 3. Historical Candle (`CandleRecord`) and Versioned Session Schedules

Parsed from Upstox V3 `data.candles` rows:

| Field | Index | Type | Description |
|---|---|---|---|
| `timestamp` | `0` | tz-aware datetime | Bar start timestamp (expected offset `+05:30`, `Asia/Kolkata`) |
| `open` | `1` | float | Opening price (must be finite and `> 0`) |
| `high` | `2` | float | Highest price (`>= max(open, close)` and `>= low`) |
| `low` | `3` | float | Lowest price (`<= min(open, close)`) |
| `close` | `4` | float | Closing price (must be finite and `> 0`) |
| `volume` | `5` | int | Traded volume (`>= 0`, `bool` rejected; `0` is counted per class, not rejected) |
| `open_interest` | `6` (optional) | int \| null | Open interest when returned (`>= 0` if present) |

Phase 1 uses versioned, date-effective NSE cash-equity schedules (`SESSION_CLASSIFICATION_VERSION = "2.0"`) in `src/fuzzy_journey/data/validation/schedules.py`. All times below are **5-minute bar-start timestamps** in IST (`Asia/Kolkata`):

| `schedule_id` | Effective Window | `continuous` Bar-Start Slots | `closing_auction` / Ambiguous Window | Source |
|---|---|---|---|---|
| `nse_eq_pre_cas_v2` | Through `2026-08-02` (all equities) | `09:15`–`15:25` (75 bars) | None (`NOT_APPLICABLE`; CAS launched `2026-08-03`) | Upstox CAS launch notice |
| `nse_eq_non_cas_v2` | From `2026-08-03` (confirmed `cas_eligible=False`) | `09:15`–`15:25` (75 bars) | None (`NOT_APPLICABLE`) | Regular NSE cash-equity CTS |
| `nse_eq_cas_2026_08_03_to_2026_12_06_v2` | `2026-08-03`–`2026-12-06` (confirmed `cas_eligible=True`) | `09:15`–`15:10` (72 bars) | `closing_auction`: `15:15`–`15:30` (wall-clock `15:15–15:35`) | Upstox CAS & revised-timings notices |
| `nse_eq_cas_from_2026_12_07_v2` | From `2026-12-07` (confirmed `cas_eligible=True`) | `09:15`–`15:25` (75 bars) | `closing_auction`: `15:30`–`15:35` (wall-clock `15:30–15:40`) | NSE Circular `NSE/CMTR/77355` (2026-11-06) |
| `nse_eq_unconfirmed_cas_2026_08_03_to_2026_12_06_v2` | `2026-08-03`–`2026-12-06` (`NOT_ASSESSED`) | `09:15`–`15:10` (72 bars guaranteed) | Ambiguous `15:15`–`15:30` held in `unclassified_extended` | Conservative unconfirmed fallback |
| `nse_eq_unconfirmed_cas_from_2026_12_07_v2` | From `2026-12-07` (`NOT_ASSESSED`) | `09:15`–`15:25` (75 bars guaranteed) | Ambiguous `15:30`–`15:35` held in `unclassified_extended` | Conservative unconfirmed fallback |
| `special_session_override_v2` | Explicit date override | Caller-supplied `[start, end]` | None | `ExchangeCalendar.special_sessions` |

Every candle is classified distinctly into `continuous`, `closing_auction`, or `unclassified_extended`. Definitive CAS or non-CAS schedules apply on/after `2026-08-03` **only** when eligibility is confirmed for that trading date (`historical_cas_eligibility_confirmed=True` or `cas_eligible_as_of_date == trading_date` with boolean `cas_eligible`). Otherwise differing-window bars are held in `unclassified_extended` and tracked in `ambiguous_cas_window_timestamps` (`UNCONFIRMED_CAS_WINDOW_NOT_ASSESSED`), separate from hard out-of-session rejections (`outside_session_timestamps`, `OUTSIDE_REGULAR_SESSION`). Usable coverage and missing-interval slots count **accepted, unique, fully valid** rows only (after OHLCV checks and duplicate rejection). `ExchangeCalendar.known_trading_dates` is applied consistently to both per-candle classification and coverage enumeration. Raw OHLCV rows and provider bytes remain unmodified.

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
| `session_classification_version` | string \| null | Schedule/classification version (`"2.0"` for historical manifests) |
| `session_schedule_ids` | list[str] | Unique versioned schedule IDs applied across the requested/observed dates |
| `session_schedule_sources` | list[str] | Official source references/URLs for each applied schedule |
| `cas_eligible_at_retrieval` | bool \| null | Tri-state BOD `cas_eligible` value observed at retrieval |
| `cas_eligible_status` | string \| null | `"eligible"`, `"not_eligible"`, `"missing"`, or `"malformed"` |
| `cas_eligible_as_of_date` | string \| null | Date (`YYYY-MM-DD`) of the BOD instrument master snapshot |
| `historical_cas_eligibility_status` | string \| null | `"CONFIRMED_ELIGIBLE"`, `"CONFIRMED_NOT_ELIGIBLE"`, `"MIXED"`, or `"NOT_ASSESSED"` |
| `source_commit_sha` | string \| null | Exact Git commit SHA executed when available (zero credentials) |

## 5. Validation Report (`<data_dir>/manifests/*.validation.json`)

| Field | Type | Description |
|---|---|---|
| `is_valid` | bool | `True` only when zero `error`-severity issues exist |
| `total_records` | int | Total parsed rows (`0` triggers `NO_DATA` error) |
| `accepted_records` | int | `total_records - rejected_records` (sum across all 3 session classes) |
| `rejected_records` | int | Unique rows with any row-level error or timestamp collision (sum across all 3 classes) |
| `received_order` | string | `"empty"`, `"ascending"`, `"descending"`, or `"unsorted"` |
| `received_chronological` | bool | Whether raw order was ascending/non-decreasing |
| `sorted_for_validation` | bool | `True` only when a copy was sorted from descending order (raw bytes untouched) |
| `coverage_status` | string | `"NO_DATA"`, `"NOT_ASSESSED"` (incomplete calendar or unconfirmed historical CAS eligibility), `"COMPLETE"`, or `"INCOMPLETE"` |
| `requested_from_date` / `requested_to_date` | string \| null | Requested inclusive date window |
| `observed_trading_dates` | list[str] | Sorted dates with at least one valid on-grid `continuous` bar |
| `missing_trading_dates` | list[str] | Expected trading dates (or absent weekdays when calendar is unverified) lacking valid `continuous` bars |
| `duplicate_timestamps` | list[str] | Colliding timestamps across all classes (all colliding rows excluded from `accepted_records`) |
| `off_grid_timestamps` | list[str] | Timestamps failing 5-minute grid alignment |
| `outside_session_timestamps` | list[str] | Hard out-of-session timestamps (rejected with `OUTSIDE_REGULAR_SESSION`) |
| `ambiguous_cas_window_timestamps` | list[str] | Differing CAS-vs-non-CAS window timestamps held in `unclassified_extended` when historical eligibility is `NOT_ASSESSED` (`UNCONFIRMED_CAS_WINDOW_NOT_ASSESSED`) |
| `expected_missing_intervals` | list[str] | Missing `continuous` 5-minute slots computed from accepted, unique, valid rows only (never auto-filled) |
| `closing_auction_missing_intervals` | list[str] | Missing `closing_auction` 5-minute slots computed from accepted, unique, valid rows only (never auto-filled) |
| `session_classification_version` | string | `"2.0"` |
| `session_schedule_ids` | list[str] | Unique schedule IDs evaluated |
| `session_schedule_sources` | list[str] | Official schedule source strings/URLs |
| `cas_eligible` / `cas_eligible_status` / `cas_eligible_as_of_date` | mixed | Snapshot BOD eligibility metadata |
| `historical_cas_eligibility_status` | string | `"NOT_APPLICABLE"`, `"CONFIRMED_ELIGIBLE"`, `"CONFIRMED_NOT_ELIGIBLE"`, `"MIXED"`, or `"NOT_ASSESSED"` |
| `continuous_session` | `SessionClassReport` | Independent stats for `continuous` bars |
| `closing_auction_session` | `SessionClassReport` | Independent stats for `closing_auction` bars |
| `unclassified_extended_session` | `SessionClassReport` | Independent stats for `unclassified_extended` bars |
| `issues` | list[object] | Structured `{severity, code, index, timestamp, message}` findings |

Each `SessionClassReport` contains: `session_class`, `total_records`, `accepted_records`, `rejected_records`, `zero_volume_records`, `ohlc_error_count`, `duplicate_timestamps`, `off_grid_timestamps`, `first_timestamp`, `last_timestamp`, `observed_dates`, `expected_missing_intervals`, and `coverage_status`.

Key error codes: `NO_DATA`, `INVALID_TIMESTAMP_TYPE`, `MISSING_TIMEZONE`, `UNEXPECTED_TIMEZONE`, `OFF_INTERVAL_BOUNDARY`, `OUTSIDE_REGULAR_SESSION`, `UNCONFIRMED_CAS_WINDOW_NOT_ASSESSED`, `INVALID_PRICE`, `HIGH_BELOW_OPEN_CLOSE`, `LOW_ABOVE_OPEN_CLOSE`, `HIGH_BELOW_LOW`, `INVALID_VOLUME`, `INVALID_OPEN_INTEREST`, `NOT_CHRONOLOGICAL`, `DUPLICATE_TIMESTAMP`, `MISSING_TRADING_DAY`.

Key warning codes: `MISSING_INTRADAY_INTERVALS` (`continuous`), `MISSING_CLOSING_AUCTION_INTERVALS` (`closing_auction`), `MISSING_OR_UNVERIFIED_TRADING_DAY`, `CAS_ELIGIBILITY_UNKNOWN`, `HISTORICAL_CAS_ELIGIBILITY_UNCONFIRMED`.

## 6. Phase 2 Canonical Schema (`canonical_candles`, `schema_version = "1.0"`)

Stored locally in SQLite (`<data_dir>/canonical/fuzzy_journey.sqlite3`; see [ADR 0001](DECISIONS/0001-phase-2-canonical-storage-sqlite.md)). Uniqueness is enforced at the database layer on:

`(provider, instrument_key, interval, bar_start_utc, corporate_action_adjustment_status, normalization_version)`

| Field | SQLite Type | Constraints / Notes |
|---|---|---|
| `exchange` | TEXT | Always `"NSE"` |
| `segment` | TEXT | Always `"NSE_EQ"` |
| `instrument_key` | TEXT | Stable primary identity (`NSE_EQ\|<ISIN>`) |
| `trading_symbol` | TEXT \| null | Instrument-master snapshot metadata only (never identity) |
| `interval` | TEXT | Always `"5m"` |
| `bar_start_utc` | TEXT | Bar-start timestamp normalized to UTC ISO 8601 (`+00:00`) using source offset |
| `bar_end_utc` | TEXT | Exclusive bar end (`bar_start_utc + 5 minutes`) |
| `exchange_local_date` | TEXT | Market date `YYYY-MM-DD` in `Asia/Kolkata` |
| `exchange_local_time` | TEXT | Market time `HH:MM:SS` in `Asia/Kolkata` |
| `original_source_timestamp` | TEXT | Exact provider timestamp string preserved verbatim |
| `open`, `high`, `low`, `close` | REAL | Finite, `> 0`, `high >= max(open, close)`, `low <= min(open, close)`, `high >= low` |
| `volume` | INTEGER | `>= 0` (zero-volume bars preserved with `ZERO_VOLUME` flag) |
| `open_interest` | INTEGER \| null | `>= 0` when present |
| `session_class` | TEXT | `"continuous"`, `"closing_auction"`, or `"unclassified_extended"` (never merged) |
| `session_classification_version` | TEXT | Phase 1 schedule version (`"2.0"`) |
| `session_schedule_id` | TEXT | Versioned schedule ID applied to the bar date |
| `cas_eligible_status` | TEXT | `"eligible"`, `"not_eligible"`, `"missing"`, or `"malformed"` |
| `historical_cas_eligibility_status` | TEXT | `"NOT_APPLICABLE"`, `"CONFIRMED_ELIGIBLE"`, `"CONFIRMED_NOT_ELIGIBLE"`, or `"NOT_ASSESSED"` |
| `provider` | TEXT | Source provider identifier (e.g., `"upstox"`) |
| `source_raw_sha256` | TEXT | Verified SHA256 digest of immutable Phase 1 raw bytes |
| `source_record_index` | INTEGER | Zero-based index inside provider `data.candles` array |
| `ingested_at_utc` | TEXT | Ingestion timestamp in UTC ISO 8601 |
| `corporate_action_adjustment_status` | TEXT | `"unconfirmed"` (no invented adjusted prices) |
| `normalization_version` | TEXT | Explicit normalization version (default `"1.0"`; changes create distinct versioned rows) |
| `schema_version` | TEXT | `"1.0"` |
| `quality_flags_json` | TEXT | JSON array of non-fatal review flags |

### Exchange Timezone Contract (Authoritative)

- The NSE exchange timezone is strictly pinned to **`Asia/Kolkata`** (`DEFAULT_EXCHANGE_TIMEZONE`).
- `load_phase1_manifest()` rejects missing, blank, non-string, malformed, `UTC`, `Asia/Dubai`, or any other non-`Asia/Kolkata` `exchange_timezone` with `RawArtifactVerificationError` before normalization or database writes.
- `normalize_raw_artifact()` enforces the same guard directly as defense-in-depth.
- Individual provider candle timestamps are still interpreted using their **actual** timezone offset when converting to canonical UTC (`bar_start_utc`, `bar_end_utc`) and `Asia/Kolkata` (`exchange_local_date`, `exchange_local_time`), attaching `NON_EXCHANGE_SOURCE_OFFSET` when the source offset is not `+05:30`.

### Replay-Equivalence Contract (Canonical Observation Identity vs. Source Provenance)

Uniqueness key: `(provider, instrument_key, interval, bar_start_utc, corporate_action_adjustment_status, normalization_version)`.

A matching uniqueness key alone does **not** prove an unchanged replay. `CanonicalCandle.replay_equivalence_map()` and `diff_canonical_fields()` compare the canonical market observation and its normalization/session interpretation, not the delivery-specific evidence record.

- **Compared canonical observation fields:** `exchange`, `segment`, `instrument_key`, `interval`, `bar_start_utc`, `bar_end_utc`, `exchange_local_date`, `exchange_local_time`, `open`, `high`, `low`, `close`, `volume`, `open_interest`, `session_class`, `session_classification_version`, `session_schedule_id`, `cas_eligible_status`, `historical_cas_eligibility_status`, `provider`, `corporate_action_adjustment_status`, `normalization_version`, `schema_version`, and sorted unique `quality_flags`.
- **Source-provenance fields excluded from observation identity:** `source_raw_sha256`, `source_record_index`, `original_source_timestamp`, and `trading_symbol`. They are retained in the append-only `canonical_observations` table, linked to the canonical candle, so an equivalent re-fetch can add provenance without being mislabeled as a market-data conflict.
- **Operational execution field:** `ingested_at_utc` is also excluded; replaying the same evidence later must not conflict only because wall-clock ingestion time differs.
- **Metadata/policy changes:** Changes to OHLCV, interval/timing, session/CAS interpretation, corporate-action status, normalization version, schema version, or quality flags remain material and produce `source_conflict` under an existing uniqueness key. Existing canonical rows are not overwritten.

### Append-only Source Provenance (`canonical_observations`)

Each delivered source observation is retained separately from canonical market-observation identity:

| Field | SQLite Type | Constraints / Notes |
|---|---|---|
| `canonical_candle_id` | INTEGER | Foreign key to `canonical_candles.id`; delete cascade |
| `provider` | TEXT | Source provider identifier |
| `source_raw_sha256` | TEXT | SHA-256 of immutable raw artifact |
| `source_record_index` | INTEGER | Zero-based position in the source payload |
| `original_source_timestamp` | TEXT | Exact provider timestamp string |
| `trading_symbol` | TEXT | null | Snapshot metadata, not identity |
| `raw_file_path` | TEXT | Relative raw artifact path |
| `manifest_file_path` | TEXT | Relative source manifest path |
| `retrieved_at_utc` | TEXT | Provider retrieval watermark |
| — | — | Unique on `(canonical_candle_id, source_raw_sha256, source_record_index)` |

Equivalent re-fetches create another source-provenance link without replacing the canonical candle. The table is append-oriented; `INSERT OR IGNORE` makes the same evidence link idempotent.

### Row-Level Outcomes

- `accepted`: valid candle inserted into `canonical_candles`.
- `duplicate_unchanged`: matching uniqueness key and zero differing material fields (in-batch or replay); no-op, existing row untouched.
- `quarantined`: invalid row (OHLC, price, volume, timezone, off-grid, out-of-session, malformed) or unconfirmed historical CAS-window row (`UNCONFIRMED_CAS_WINDOW_NOT_ASSESSED`).
- `source_conflict`: matching uniqueness key with one or more differing material fields (in-batch or cross-artifact); existing canonical row preserved untouched, incoming row written to `quarantine_records` with differing field names listed.

### Non-Fatal Quality Flags (Preserved, Never Silently Deleted)

- `ZERO_VOLUME`: valid bar with `volume == 0`.
- `HIGH_INTRABAR_RANGE_OUTLIER`: `(high - low) / open > outlier_max_bar_range_pct` (default `0.20`, documented reviewable heuristic — **never discards data**).
- `NON_EXCHANGE_SOURCE_OFFSET`: tz-aware source timestamp used an offset other than `Asia/Kolkata` (`+05:30`); converted accurately to UTC and IST using its actual offset.

*(Note: Phase 1's raw validator strictly flags non-`+05:30` offsets as `UNEXPECTED_TIMEZONE`; Phase 2's normalizer accepts valid tz-aware offsets by converting them accurately while attaching `NON_EXCHANGE_SOURCE_OFFSET` for auditability.)*

## 7. Quarantine Table (`quarantine_records`) & Canonical Ingestion Manifest (`canonical_*.json`)

`quarantine_records` preserves `provider`, `source_raw_sha256`, `source_record_index`, `source_raw_file_path`, `source_manifest_file_path`, `normalization_version`, `schema_version`, parseable `instrument_key`/`trading_symbol`/`interval`/`original_source_timestamp`/`bar_start_utc`/`exchange_local_date`/`exchange_local_time`, `session_class`, `session_classification_version`, `session_schedule_id`, `cas_eligible_status`, `historical_cas_eligibility_status`, `corporate_action_adjustment_status`, `outcome` (`"quarantined"` or `"source_conflict"`), `reason_codes_json`, `validation_messages_json`, `raw_payload_json`, and `ingested_at_utc`. Uniqueness is enforced on `(provider, source_raw_sha256, source_record_index, normalization_version, outcome)`.

**Evidence guarantee for `raw_payload_json`:** On both row-level quarantine and cross-artifact conflicts, `raw_payload_json` is populated directly from the parsed source row carried in `NormalizationBatch.raw_payload_by_index` (never reconstructed from OHLCV subsets), preserving extra provider fields and parsed JSON types (`int` vs. `float`, `bool`, `null`, nested objects/arrays). Because JSON re-serialization may alter original whitespace or numeric token text, **the immutable raw file referenced by `source_raw_file_path`, verified by `source_raw_sha256`, and indexed by `source_record_index` remains the authoritative byte-level source record.**

Canonical manifests (`<data_dir>/manifests/canonical_<provider>_<safe_key>_<interval>_<from>_<to>_nv<ver>.json`) record relative paths only (no absolute user paths or credentials), `run_id`, `run_key`, `status`, `dry_run`, `database_modified`, source SHA256, schema/normalization/session versions, schedule IDs/sources, row-outcome counts, `zero_volume_accepted`, `outlier_flagged_accepted`, separate `continuous_accepted` / `closing_auction_accepted`, missing intervals/trading dates, `coverage_status`, `warnings`, `provenance`, and `source_commit_sha`.

**Manifest integrity note:** canonical manifest writers publish a detached `.sha256` sidecar. This detects accidental or one-sided alteration, but it is **not** a digital signature. A checksum and its manifest can both be replaced by an actor who controls both; pin or back up the expected checksum independently for stronger tamper evidence (see [ADR 0002](DECISIONS/0002-manifest-authenticity-and-data-truth-controls.md)).

## 8. Data-Truth Closure Additions (PR #8 — Draft)

- **`InstrumentLifecycle` (`src/fuzzy_journey/data/models.py`):** optional verified `listing_date`/`delisting_date`, `verified` flag, source provenance/SHA-256, and `InstrumentIdentityChange` history. Today's BOD master never sets `verified=True`.
- **Durable Backfill Journal (`backfill_state.sqlite3`, `src/fuzzy_journey/data/ingestion/backfill.py`):** `backfill_chunks` and `backfill_attempts` track chunk statuses (`PENDING`, `SUCCEEDED`, `SUCCEEDED_NO_DATA`, `FAILED_RETRYABLE`, `FAILED_PERMANENT`) and repeated-delivery classification (`INITIAL_DELIVERY`, `IDENTICAL_DELIVERY`, `CHANGED_DELIVERY`) separately from `canonical_candles`.
- **Completeness Report (`src/fuzzy_journey/data/validation/completeness.py`, schema `"1.1"`):** deterministic JSON (+ `.sha256` sidecar) and CSV reports. Raw candle hashes are labelled `source_raw_artifact_sha256s` (not manifest hashes). Session-level counts separate continuous and closing-auction expected/observed/missing bars, unknown-CAS observations and unexpected observations; the report includes strict 7-point `COMPLETE` gate reasons.
- **Versioned Trading Calendar (`TradingCalendarSnapshot`, `src/fuzzy_journey/data/validation/calendar.py`, schema `"1.0"`):** `CalendarSourceRef` (URL, circular ref, publication/retrieval UTC timestamps, SHA-256), `CalendarDayRule` (`regular_trading_day`, `exchange_holiday`, `special_session`, `muhurat_session`, `shortened_session`, `exceptional_closure`, `timing_change`, `pending_session`, optional CAS vs non-CAS split bounds), `weekend_holidays`, `pending_dates`, and fail-closed `calendar_complete` validation.
- **Canonical observations & append-only revisions (Phase 3.5, F5):**
  - `canonical_observations` adds `delivery_classification` (`'initial_delivery'` | `'identical_delivery'`), `from_date`, and `to_date` (safe idempotent `ALTER TABLE` migration for older DBs). `NON_EXCHANGE_SOURCE_OFFSET` is excluded from `replay_equivalence_map()` so equivalent UTC/IST timestamp strings deduplicate cleanly while preserving the flag on stored rows.
  - `observation_revisions` is an append-only table (enforced via `BEFORE UPDATE` / `BEFORE DELETE` triggers) recording changed-value deliveries linked to `canonical_candle_id`, `prior_source_raw_sha256`, `prior_source_record_index`, `incoming_source_raw_sha256`, `incoming_source_record_index`, `classification='changed_delivery'`, `changed_fields_json`, `raw_payload_json`, `raw_file_path`, `manifest_file_path`, `from_date`, `to_date`, `retrieved_at_utc`, and `ingested_at_utc`. `quarantine_records` also records nullable `prior_canonical_candle_id`, `prior_source_raw_sha256`, `prior_source_record_index`, and `changed_fields_json`.
- **Canonical manifest semantic digest & trust labels (Phase 3.5, F12):**
  - `SourceManifestRef` adds `isin`, `schema_version`, `manifest_semantic_sha256` (`manifest_digest_version="1.0"`, computed over sorted compact JSON excluding self-hashes), and `integrity_status` (`"TAMPER_EVIDENT_ONLY"` when detached `.sha256` matches, `"UNSIGNED_LEGACY"` under explicit opt-in — never `"AUTHENTICATED"` without an external trusted signature). Optional BOD snapshot cross-check verifies `(instrument_key, trading_symbol, ISIN)` and `expected_bod_master_sha256` before DB writes.
- **Deterministic dataset snapshot (`src/fuzzy_journey/data/canonical/snapshot.py`, schema `"1.0"`):**
  - `build_dataset_snapshot()` / `scripts/build_dataset_snapshot.py` emit `snapshot_id = "snap_<sha256[:16]>"` and full `snapshot_digest` over cohort, sorted raw/manifest digests, order-independent canonical candle/observation content digests, revision digest, corporate-action register digest, calendar snapshots/source SHA-256s, lifecycle digest, tick-size unit status, normalization/feature versions, code SHA, backfill journal summary, per-instrument completeness statuses, and fail-closed `final_gate_status` (`PASS` | `BLOCKED`).
- **Corporate Actions & Price Basis (`src/fuzzy_journey/data/corporate_actions/`, policy/manifest `"1.0"`):**
  - `PriceBasis`: `RAW_UNADJUSTED`, `PROVIDER_ADJUSTED`, `SPLIT_BONUS_ADJUSTED`, `DIVIDEND_ADJUSTED`, `TOTAL_RETURN`, `UNCONFIRMED`.
  - `CorporateActionType`: `stock_split`, `bonus_issue`, `rights_issue`, `cash_dividend`, `special_dividend`, `merger`, `demerger`, `reverse_split`, `identity_change`, `other`.
  - `AdjustedCandle` and `AdjustmentManifest` are kept strictly separate from raw `CanonicalCandle` records and raw files. Real Upstox V3 series empirically appear back-adjusted for splits and bonuses (`KOTAKBANK` `5:1` split `2026-01-14`, `RELIANCE` `1:1` bonus `2024-10-28`, `HDFCBANK` `1:1` bonus `2025-08-26`), **do not** double-adjust them; official Upstox docs remain silent, so `provider_price_basis_status` remains `UNCONFIRMED`.
