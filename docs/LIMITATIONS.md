# Phase 3 / 3.1 Limitations and Scope Mapping

## Current Phase Status

- **Phase 0 (Repository Foundation):** Completed and merged into `main` via PR #1 (`ed5d0d8`).
- **Phase 1 (Data-Source and Instrument Foundation):** Completed and merged into `main` via PR #3 (`8fa9ab5fcef06249f7ab8aaec72c9932bc26b34a`).
- **Phase 2 (Canonical Data Pipeline):** Completed and merged into `main` via PR #4 (`8737a5219521bb009772d85a7bc4a46d78295460`; local SQLite via `CanonicalStore`).
- **Phase 3 / 3.1 (Technical Feature Engine & Integrity Remediation):** Completed and merged into `main` via PR #5 (`d82563ad`); Issue #6 closed.
- **Audit remediation:** Open Draft PR #8 (`fix/e2e-audit-hardening`), unmerged and pending independent review plus evidence-dependent gates.
- **Phase 3.5 (Data Truth Gate, Issue #7):** Authorized on `2027-01-02` for implementation, primary-source evidence collection, and bounded private historical backfill (`10` watchlist symbols, `2022-01-01..2027-01-01`). Lives in open Draft PR #8 (`fix/e2e-audit-hardening`, unmerged). Status: **`ENGINEERING_IMPLEMENTATION: PASS`**, **`DATA_TRUTH_GATE: BLOCKED`** pending unresolved external evidence (see [PHASE_3_5_CLOSEOUT.md](PHASE_3_5_CLOSEOUT.md)).
- **Phases 4–8:** Not authorized / not started; require separate owner authorization.

## Implemented in Phase 1

- Extended `AppConfig` with pinned official Upstox HTTPS origins, `upstox_access_token` (`SecretValue`) supporting access-token and read-only Analytics Token aliases with conflict detection, `upstox_token_source` (name only), and `discover_credential_env_vars()` (names and presence booleans only).
- Added `configs/instruments.yaml` (provisional 10-symbol NSE cash-equity watchlist, zero hardcoded ISINs/keys).
- Implemented `src/fuzzy_journey/data/`:
  - `models.py` (immutable records including tri-state `cas_eligible`/`cas_eligible_status` on `InstrumentRecord` and session-classification/schedule/`source_commit_sha` provenance fields on `ManifestRecord`).
  - `instruments/` (bounded gzip JSON parsing, strict `NSE_EQ`/`EQ`/`NSE` filtering, strict tri-state `cas_eligible` parsing without coercion, `NSE_EQ|<ISIN>` format validation, unique symbol and key resolution).
  - `providers/` (`MarketDataProvider` protocol and read-only `UpstoxProvider` with pinned `https://api.upstox.com` origin, pinned official BOD URLs, master-verified NSE EQ requests, `follow_redirects=False`, timeouts, immediate `401`/`403` stop, strict RFC 9110 `Retry-After` handling with no early retry, redacted errors).
  - `validation/` (Option A CAS `v2.0` remediation: versioned date-effective `SessionSchedule` resolver in `schedules.py` covering pre-`2026-08-03` regular sessions, confirmed legacy/revised CAS and non-CAS schedules, and conservative unconfirmed schedules that hold differing-window bars in `unclassified_extended`; usable-only coverage calculated from accepted, unique, valid rows; consistent `known_trading_dates` date classification; separate `continuous`, `closing_auction`, and `unclassified_extended` `SessionClassReport` stats; empty `NO_DATA` rejection).
  - `ingestion/` (atomic raw persistence verbatim, SHA256 checksums, manifests with schedule version/sources/`source_commit_sha`, validation report JSON).
- Added `scripts/fetch_sample_history.py` (auto-loads `./.env` when present, respects `FUZZY_JOURNEY_DATA_DIR`, enforces master verification on direct `--instrument-key`, reports separate continuous/CAS/unclassified counts and `source_commit_sha`, supports public `--instruments-only` and local-only `--smoke-test`).
- Added unit and mocked HTTP integration tests (no live credentials in CI).
- Added `docs/UPSTOX_INTEGRATION.md`, `docs/DATA_DICTIONARY.md`, and `docs/DATA_LICENSE_AND_PROVENANCE.md`.

## Implemented in Phase 2

- Added [ADR 0001](DECISIONS/0001-phase-2-canonical-storage-sqlite.md) documenting the local stdlib SQLite decision behind a modular `CanonicalStore` protocol (no PostgreSQL deployment yet).
- Added `src/fuzzy_journey/data/canonical/`:
  - `models.py` (`CanonicalCandle`, `QuarantineRecord`, `SourceManifestRef`, `NormalizationBatch`, `IngestionRunSummary`, `RowOutcome`, `CANONICAL_SCHEMA_VERSION = "1.0"`).
  - `normalizer.py` (safe path confinement and SHA256 verification of immutable Phase 1 raw bytes, tz-offset-aware UTC normalization with `Asia/Kolkata` market dates, bar-start/exclusive bar-end `5m` convention, CAS v2.0 schedule preservation, row-level quarantine, zero-volume preservation, reviewable outlier flagging, in-batch duplicate/conflict handling, usable-only coverage reporting).
- Added `src/fuzzy_journey/data/storage/`:
  - `base.py` (`CanonicalStore` protocol).
  - `sqlite_store.py` (`SQLiteCanonicalStore` with WAL mode, `synchronous=FULL`, strict `UNIQUE`/`CHECK` constraints, explicit `BEGIN IMMEDIATE`/`COMMIT`/`ROLLBACK` transactions, no-overwrite conflict quarantining, idempotent quarantine writes, and read-only `--dry-run` simulation).
- Added `scripts/normalize_canonical.py` (offline CLI consuming Phase 1 manifests with zero Upstox token requirement, writing relative-path canonical manifests under `<data_dir>/manifests/`).
- Updated `ARCHITECTURE.md` status/Phase 2 section and `docs/DATA_DICTIONARY.md`.

## Implemented in Phase 3 / 3.1 (Merged PR #5) and Audit Remediation (Draft PR #8)

- Added pure-Python, strictly causal, atomic feature engine under `src/fuzzy_journey/features/` (zero new runtime dependencies, zero SQLite coupling) and [docs/FEATURE_ENGINE.md](FEATURE_ENGINE.md):
  - `config.py` (`FeatureConfig`, defensive tuple copying, controlled feature schema/engine versions `1.3`, config-hash version `1.1`, burn-in policy version `1.1`, and default `250`-bar readiness floor).
  - `session.py` (`SessionContext`, 5m IST grid alignment, versioned Phase 1/2 schedule & calendar validation, expected-slot completeness reporting including opening/interior/closing gaps, missing sessions, and `session_complete_as_of_utc` in-progress boundaries).
  - `models.py` (immutable `FeatureRecord` with series lineage/digest/burn-in/causal VWAP completeness fields, `SessionCompleteness`, `SessionCompletenessReport`, `IntradayGap`, `FeatureBatchSummary`, `FeatureBatchResult`, `FeatureInputError`, frozen `MappingProxyType` mappings).
  - `indicators/` (`EMAIndicator`, `WilderRSIIndicator`, `WilderATRIndicator`, `SessionVWAPProxyIndicator`, `RollingVolumeIndicator`, `ReturnsIndicator`, `RealizedVolatilityIndicator`, `VolatilityRegimeIndicator`, `nearest_rank_percentile` — each with `.clone()` and non-finite overflow guards).
  - `engine.py` (`FeatureEngine` with compute-then-commit atomic `.step()`, `compute_feature_batch`, `compute_features`).
- Draft PR #8 adds audit-hardening and data-truth controls: immutable content-addressed artifact publication; retrieval-watermark checks; manifest detached checksums and explicit legacy unsigned-manifest opt-in; source-provenance links separated from canonical market-observation identity; SQLite append-only `canonical_observations`; strict provider/ISIN/tick-size/lot-size input validation; timezone-aware retrieval-date handling; CAS/calendar CLI inputs and meaningful quarantine/conflict exit codes.
- Draft PR #8 also adds descriptive `overnight_gap_return`, intraday-only ATR and realized-volatility series, a prior-only intraday volatility regime, and a same-time-slot prior-session median/relative-volume baseline with a minimum-history gate. These outputs are not signals.
- Enforces single `NSE`/`NSE_EQ`/`5m` instrument, strictly chronological unique non-overlapping on-grid bars, IST date/time consistency, `continuous` session only, `available_at_utc == bar_end_utc`, gap flagging without fabrication, quality-flag propagation, and `CORPORATE_ACTION_ADJUSTMENT_UNCONFIRMED` warnings.

## Audit remediation status (Draft PR #8; not merged)

The following audit findings now have an implementation tranche in `fix/e2e-audit-hardening`; they remain pending exact-head CI and independent review:

- **F5 — overlapping re-fetches:** immutable content-addressed raw artifact paths prevent a new fetch from overwriting earlier raw evidence.
- **F6 — retrieval watermark:** canonical normalization quarantines bars whose completion exceeds the manifest retrieval timestamp.
- **F8 — overnight/intraday decomposition:** separate overnight gap return, intraday ATR, and intraday realized-volatility fields are added without replacing the existing total measurements.
- **F9 — time-of-day volume baseline:** same-slot median and relative volume use prior sessions only, with configurable lookback and minimum history.
- **F10 — calendar/CAS CLI plumbing:** `normalize_canonical.py` accepts a calendar JSON file and an explicit historical-CAS confirmation declaration.
- **F12 — manifest integrity:** canonical manifests are accompanied by detached SHA-256 sidecars; the sidecar is an integrity check, not an authenticated digital signature.
- Additional hardening covers provider payload validation, timezone-aware retrieval handling, immutable canonical provenance links, SQLite finite-value / interval constraints, strict calendar types, and regression tests.

## Still blocked or not implemented

- **F7 — provider corporate-action price adjustment:** Official Upstox V3 HTML docs (`d4011e3af89f...`) remain silent (`0` mentions of adjustments). Live empirical inspection (`2027-01-02`) of `KOTAKBANK` `5:1` split (`2026-01-14`), `RELIANCE` `1:1` bonus (`2024-10-28`), and `HDFCBANK` `1:1` bonus (`2025-08-26`) indicates Upstox V3 candles are **empirically back-adjusted for splits and bonuses** (do **not** double-adjust!), while cash dividends, demergers (`RELIANCE`/Jio Financial `2023-07-20`), mergers (`HDFCBANK`/`HDFC` `2023-07-01`), and retrospective revision timing remain unconfirmed. Upstox `/v2/fundamentals/:isin/corporate-actions` returned `2026`-only events across all 10 watchlist ISINs (not a full 2022–2026 register). `provider_price_basis_status` therefore remains `UNCONFIRMED`.
- **Real vendor OHLC corruption caught (2024-06-25T09:15:00+05:30):** Three real Upstox V3 opening bars violate OHLC inequalities (`HDFCBANK` `low=837.4 > open=835.6`, `ICICIBANK` `low=1171.0 > open=1170.25`, `BHARTIARTL` `high=1429.85 < open=1434.0`). `UpstoxProvider.parse_historical_response()` now defers OHLC inequality checks to Phase 1/2 quarantine so raw bytes stay archived verbatim and the 3 corrupt bars are quarantined (`LOW_ABOVE_OPEN_CLOSE` / `HIGH_BELOW_OPEN_CLOSE`) without entering `canonical_candles`.
- **Point-in-time historical universe reconstruction:** Upstox publishes daily BOD snapshots only; no archived historical instrument-master endpoint is documented. `InstrumentLifecycle` models verified listing/delisting/identity-change bounds and blocks `COMPLETE` when unverified, without fabricating dates.
- **Complete authoritative NSE calendar:** Versioned snapshots exist for `2022–2025` (`nse_eq_calendar_{2022,2023,2024,2025}_v1_partial.json`), `2026` (`v1` + `v2` incorporating primary `NSE/CMTR/77355.zip` / CAS 2.0 FAQ + `CMTR/73362`, `74466.zip`, `76170`, `76963.zip`), and partial `2027` (`CMTR/78111`). **All** snapshots intentionally keep `calendar_complete: false` pending exhaustive annual circular sweeps, direct archival of ad-hoc 2024 circulars (Jan 22 closure, Jan 20/Mar 2/May 18 DR Saturday sessions, Nov 20 MH election closure), and NSE's future `2027-10-29` Muhurat timing circular.
- **Tick-size unit interpretation:** Upstox's `instruments/` doc omits units (`rupees` vs `paise`) while showing `"tick_size": 5.0`. Across all 10 watchlist stocks (`2026-12` bars), observed minimum price increments (`0.05` for `HDFCBANK`/`KOTAKBANK` with BOD `tick_size=5.0`; `0.1` for the other 8 with `tick_size=10.0`) corroborate paise — **corroborating evidence only**, so `tick_size_unit_status` remains `"unconfirmed"` and `require_verified_tick_size_unit()` stays fail-closed.
- **Manifest authenticity:** Per [ADR 0002](DECISIONS/0002-manifest-authenticity-and-data-truth-controls.md), detached `.sha256` sidecars detect accidental or one-sided alteration only — they are **not** digital signatures. Same-UID actors with write access can rewrite both manifest and sidecar; unmanaged local HMAC/signing keys are intentionally not added.
- **No Phase 4+ scope:** No signal engine, BUY/SELL recommendations, ML/deep-learning/RL prediction, backtesting engine, paper trading, human-review workflow, live order placement, or public/multi-user market-data display is included. Later phases remain separate authorization gates.

## Known Limitations & Unverified Items

- **Upstox private-use-only constraint:** Per the official [Upstox API Usage Policy](https://upstox.com/developer/api-documentation/api-usage-policy/), Upstox data is strictly for the account holder's private research and local storage. It cannot power public/multi-user websites, apps, educational products, or paper-trading platforms, and cannot be redistributed.
- **Live authenticated smoke-test provenance reconciliation:** An earlier Phase 1 remediation report listed authenticated fetch as `NOT VERIFIED` before a local `.env` token was configured. Subsequently, live smoke tests were executed on source commit **`b0466fca9642dfb05efaa149115225360e0f0779`** (`RELIANCE` retrieved `2026-12-31T15:02:08.939087+00:00`, `608` bars, sha256 `20edbae1ee90d11c5709f855209da68de2ce9e2280a1b9188fa15e713d2faeea`; `INFY` retrieved `2026-12-31T15:02:55.029543+00:00`, `608` bars, sha256 `9154150e8d247315c85b995d764e80069273f33dccbc4166c327aafff2cb6be1`; public BOD master sha256 `0a809860ebf3e8da439cbef24a4e7b6df4f03cc8d4fe12fa6818260b51d6d259`). Those original raw files and manifests remain preserved unchanged under gitignored `data/`. Later manifests record `source_commit_sha` automatically.
- **Historical `cas_eligible` snapshot limitation:** The Upstox BOD master reports `cas_eligible` only as of its download date (`2026-12-31` in the saved snapshot; `225` `True`, `2,620` omitted/`None`). It does **not** prove historical CAS eligibility for earlier dates on/after `2026-08-03` (e.g., `2026-12-01..2026-12-10`), so those dates use conservative unconfirmed schedules where differing-window bars (`15:15..15:30` before `2026-12-07`, `15:30..15:35` from `2026-12-07`) are held in `unclassified_extended` (`UNCONFIRMED_CAS_WINDOW_NOT_ASSESSED`, CLI exit `1`) and historical eligibility/coverage remain `NOT_ASSESSED`. Dates prior to `2026-08-03` use `nse_eq_pre_cas_v2` (`NOT_APPLICABLE`).
- **Unexplained observed CAS-window anomalies:** In both `RELIANCE` and `INFY` raw `2026-12-01..2026-12-10` V3 responses: (a) Dec 1–4 end at `15:25` (no `15:30` bar despite the documented pre-Dec-7 `15:15–15:35` CAS window), (b) `15:15` and `15:20` on Dec 1–4 have `volume=0` with flat OHLC equal to `15:10` close, (c) `15:30` on Dec 7–10 has `volume=0` with flat OHLC equal to `15:25` close, and (d) on **`2026-12-08`**, both stocks have `volume=0` and flat OHLC on **both** `15:30` and `15:35`. Causes are unconfirmed from provider metadata; Phase 1 preserves raw rows verbatim and does not guess.
- **Corporate-action adjustment policy:** Recorded as `unconfirmed` until empirically checked against known split/bonus ex-dates.
- **Exchange holiday calendar:** Phase 1 does not bundle an official NSE holiday/special-session calendar. Without an authoritative `ExchangeCalendar`, range coverage is reported as `NOT_ASSESSED` rather than falsely claiming completeness.
- **Timestamp bar-convention:** All session schedules assume 5-minute bar-start timestamps in `Asia/Kolkata` (`09:15–15:25` for non-CAS and post-`2026-12-07` CAS continuous; `09:15–15:10` for pre-`2026-12-07` CAS continuous; `15:15–15:30` legacy CAS; `15:30–15:35` revised CAS).
- **Descending provider ordering:** When Upstox returns candles newest-first, raw bytes remain untouched verbatim while a sorted copy is validated with `received_order="descending"` and `sorted_for_validation=True` recorded explicitly.
- **Direct `--instrument-key` fetch latency:** Triggers a fresh BOD instrument master fetch unless a pre-fetched catalog is passed via the Python API.
- **Reviewable outlier heuristic:** `DEFAULT_OUTLIER_MAX_BAR_RANGE_PCT = 0.20` flags bars with `HIGH_INTRABAR_RANGE_OUTLIER` for review and never discards data; changing the threshold under the same `normalization_version` produces `source_conflict` under the canonical material-field replay-equivalence contract rather than silently leaving old flags unchanged; source-delivery provenance fields are tracked separately.
- **Quarantine `raw_payload_json` vs. authoritative raw bytes:** `raw_payload_json` stores a deterministic JSON re-serialization of the complete parsed source row (including extra provider fields and parsed JSON types), not guaranteed byte-for-byte identical whitespace/numeric token text to the raw file; retrieve the authoritative bytes from `source_raw_file_path` after verifying `source_raw_sha256` and selecting `source_record_index`.
- **Single-exchange timezone pinning:** Phase 2 manifests must declare `exchange_timezone == "Asia/Kolkata"`; non-NSE manifest timezones (`UTC`, `Asia/Dubai`, blank, missing, or malformed) are refused before normalization or DB writes.
- **Python 3.12:** NOT VERIFIED (only Python `3.11` is pinned and tested).
- **Minimal container timezone data:** `ZoneInfo("Asia/Kolkata")` depends on OS `tzdata`.
- **GitHub Actions Node.js 20 annotation:** `actions/checkout@v4`, `actions/setup-python@v5`, and `astral-sh/setup-uv@v5` emit a non-blocking Node.js 20 deprecation notice on GitHub runners.
- **OHLCV-derived `session_vwap_proxy`:** Phase 3 computes `session_vwap_proxy` from bar typical price `(high + low + close) / 3` and volume, resetting per `exchange_local_date`. It is **not** exact transaction-level VWAP (which requires tick/trade data).
- **Deferred `ARCHITECTURE.md` paths:** `configs/strategy.yaml`, `docs/BACKTESTING_POLICY.md`, `tests/regression/`, and `reports/` remain deferred until their authorized phases.
