# Phase 3.5 Closeout Report — Data Truth Gate

- **Milestone:** Phase 3.5 — Data Truth Gate Before Any Backtesting ([Issue #7](https://github.com/adrsh-raj/fuzzy-journey/issues/7))
- **PR:** [#8 — fix/e2e-audit-hardening](https://github.com/adrsh-raj/fuzzy-journey/pull/8) (open, **Draft**, **unmerged**)
- **Date (UTC):** `2027-01-02`
- **Authorization:** Founder authorized Phase 3.5 implementation, primary-source evidence collection, and bounded read-only private historical acquisition for the configured 10-symbol watchlist (`2022-01-01..2027-01-01`). **No Phase 4+, signals, backtesting, ML/DL/RL, paper/live trading, broker orders, or PR merge authorized.**

## 1. Overall Verdict (Partial-Close Rule)

- **`ENGINEERING_IMPLEMENTATION: PASS`**
- **`DATA_TRUTH_GATE: BLOCKED`**
- **Verdict:** **`ENGINEERING COMPLETE / DATA GATE BLOCKED`**

Issue #7 MUST remain open and PR #8 MUST remain Draft/unmerged until the external evidence blockers in Section 7 are resolved or formally waived by the founder.

## 2. Work Package & Findings Matrix (F5–F12)

| Finding / WP | Implementation Status | Empirical / Test Evidence | Remaining External Blocker |
|---|---|---|---|
| **F5 / WP A** — Replay identity, provenance & revisions | **PASS** | `canonical_observations` tracks `delivery_classification` (`initial_delivery` / `identical_delivery`), `from_date`, `to_date`; append-only `observation_revisions` table + triggers link changed vendor values to prior `canonical_candle_id`/`sha256`/`index`. `NON_EXCHANGE_SOURCE_OFFSET` excluded from `replay_equivalence_map()`. Live `--refetch-completed` on `RELIANCE`/`INFY` `2026-12` returned `IDENTICAL_DELIVERY`. 2-day cross-delivery replay (`2026-12-31` vs `2027-01-02`) raised `1,176` metadata-only `cas_eligible_status` revisions (`588`×2), **0** OHLCV revisions. | None for engineering; `1,176` legacy metadata revisions stay explicitly audited. |
| **F6 / WP B** — Retrieval watermark end-to-end | **PASS** | Fixed naive `SourceManifestRef.retrieved_at_utc` bug in `normalizer.py`, naive clock check in `upstox.py`, naive watermark check in `pipeline.py`. Strict `bar_end_utc <= retrieved_at_utc` tested at `-1µs`, `==`, `+1µs`, offset-equivalent, mixed batch, and direct bypasses. | None. |
| **F7 / WP C** — Corporate actions & price basis | **PASS (code) / BLOCKED (official docs & full action register)** | Official Upstox V3 docs (`d4011e3af89f...`) remain silent (`0` mentions of adjustments). Live Upstox `/v2/fundamentals/{isin}/corporate-actions` returned `2026`-only recent events (not 2022–2026 history). Live 5m V3 event-window checks show empirical back-adjustment for **splits** (`KOTAKBANK` `5:1` `2026-01-14`) and **bonuses** (`RELIANCE` `1:1` `2024-10-28`, `HDFCBANK` `1:1` `2025-08-26`). **Do NOT double-adjust Upstox V3 candles.** | Official provider adjustment documentation, dividends/mergers/demergers methodology (`RELIANCE`/Jio `2023-07-20`, `HDFCBANK`/`HDFC` `2023-07-01`), and retrospective revision timing remain unconfirmed → `provider_price_basis_status="UNCONFIRMED"`. |
| **F8 / WP D** — Overnight vs intraday risk | **PASS** | Separate `overnight_gap_return`, `intraday_bar_log_return`, `atr_intraday`, `realized_volatility_intraday`, `volatility_regime_intraday` (`v1.5`). Added `and not opening_gap` guard so a missing opening bar never bridges an overnight gap. Verified across `84,563` real `RELIANCE` pre-CAS bars. | None. |
| **F9 / WP E** — Same-slot relative volume | **PASS** | Keyed by `session_class:slot_regime:HH:MM` (isolates `special_override` & CAS from regular continuous slots); exposes `same_slot_sample_count`, `same_slot_identity`, `same_slot_diagnostic` (`OK` / `INSUFFICIENT_HISTORY` / `ZERO_MEDIAN_BASELINE`). Verified live on `RELIANCE` (`2024-11-01` Muhurat `18:00` isolated with `n=0`). | None. |
| **F10 / WP F** — Versioned NSE calendars & CAS 2.0 | **PASS (code) / BLOCKED (complete coverage)** | Archived & SHA-256 verified primary `NSE/CMTR/77355.zip` (inner `CMTR77355.pdf` + `Annexure A` + `Annexure B` CAS 2.0 FAQ), `CMTR73362`, `CMTR74466.zip`, `CMTR76170`, `CMTR76963.zip`, plus 2022–2025 holiday/Muhurat/Budget/election PDFs. Added `configs/calendars/nse_eq_calendar_{2022,2023,2024,2025}_v1_partial.json` and `nse_eq_calendar_2026_v2.json`. | All snapshots intentionally remain `calendar_complete: false` pending exhaustive annual circular sweeps, direct archival of ad-hoc 2024 PDFs (Jan 22 closure, Jan 20/Mar 2/May 18 DR Saturday sessions, Nov 20 election closure), historical per-date CAS eligibility archive, and future `2027-10-29` Muhurat timings circular. |
| **F12 / WP G** — Manifest digest & trust boundary | **PASS** | Added `compute_manifest_semantic_digest()` (`manifest_digest_version="1.0"`, excluding self-hashes), `from_date <= to_date`, `schema_version`, `isin`, `provider`, `resolve_price_basis()`, optional BOD `(key, symbol, ISIN)` & `expected_bod_master_sha256` cross-check in loader and CLI, explicit `TAMPER_EVIDENT_ONLY` / `UNSIGNED_LEGACY` labels (never `AUTHENTICATED`). ADR 0002 updated. | No external Ed25519 signing/KMS root of trust (deferred per ADR 0002 for single-UID local research). |
| **WP H** — Instrument lifecycle & universe | **PASS (code) / BLOCKED (source provenance)** | `InstrumentLifecycle` enforces provenance/SHA-256/UTC cutoff and fails closed. 10-symbol watchlist labeled `fixed_engineering_sample_not_survivorship_free`. | Archived official NSE/issuer listing/identity documents with SHA-256 digests not yet bundled into local lifecycle JSONs. |
| **WP I** — Tick-size units | **BLOCKED (`unconfirmed`)** | Live `2026-12` price increments across all 10 symbols match paise (`5.0` → `0.05`, `10.0` → `0.10`), alongside `CMTR/62174` & `CMTR/76441`. Kept `tick_size_unit_status="unconfirmed"` and `require_verified_tick_size_unit()` fail-closed. | No authoritative Upstox documentation states the `tick_size` unit (`rupees` vs `paise`). |
| **WP J** — Bounded backfill & snapshot | **PASS (acquisition & snapshot)** | Fixed live `Content-Encoding: gzip` double-decode bug, deferred row-level OHLC inequalities to Phase 1/2 quarantine, and fixed `snapshot.py` `unassessed_date_ranges` string-list serialization (`v2` snapshot). `610/610` monthly chunks `SUCCEEDED`, `926,161` raw bars, `921,268` canonical rows persisted privately under gitignored `data/` (`1.1G` total). Reproducible snapshot built (`snap_769348d21b933c51`). | Gate remains `BLOCKED` (expected & honest) on external evidence items above. |

## 3. Acquired Private Dataset & Cohort (Never Committed to Git)

- **Cohort (`configs/instruments.yaml`, fixed engineering sample — NOT survivorship-free):** `10` symbols (`RELIANCE`, `HDFCBANK`, `ICICIBANK`, `INFY`, `TCS`, `SBIN`, `BHARTIARTL`, `LT`, `AXISBANK`, `KOTAKBANK`).
- **Provider / Endpoint / Range:** Upstox V3 `/v3/historical-candle/.../minutes/5/...`, `2022-01-01` → `2027-01-01` (`61` monthly chunks/symbol = `610/610` `SUCCEEDED`, `0` retries, `0` failures).
- **Observed trading dates:** `2022-01-03` through `2027-01-01` (`1,240` dates/symbol).
- **Raw rows:** `926,161` (`92,608` `RELIANCE` due to `2023-07-20` Jio Financial demerger special pre-open starting `10:00`, `92,617` each for the other 9).
- **Canonical DB (`data/canonical/fuzzy_journey.sqlite3`):** `921,268` accepted canonical rows, `921,268` append-only `canonical_observations` (`initial_delivery`), `1,176` append-only `observation_revisions` (all `cas_eligible_status` legacy-replay metadata diffs; **0** OHLCV diffs), `6,109` `quarantine_records` (`2,930` `UNCONFIRMED_CAS_WINDOW_NOT_ASSESSED`, `1,960` `OUTSIDE_REGULAR_SESSION` from unverified special sessions, `1,176` `SOURCE_VALUE_CONFLICT` metadata-only, `3` genuine vendor OHLC corruptions on `2024-06-25T09:15:00+05:30` across `HDFCBANK`, `ICICIBANK`, `BHARTIARTL`, plus `40` legacy Dec 1–10 CAS-window duplicates).

## 4. Per-Instrument Completeness Summary (`2022-01-01..2027-01-01`, no unified lifecycle/calendar)

| Symbol | Instrument Key | Status | Canonical Valid | Zero-Vol Valid | Quarantined | Notes |
|---|---|---|---:|---:|---:|---|
| `AXISBANK` | `NSE_EQ|INE238A01034` | `INCOMPLETE` | `92,128` | `1` | `489` | `293` unassessed CAS + `196` special-session |
| `BHARTIARTL` | `NSE_EQ|INE397D01024` | `INCOMPLETE` | `92,127` | `1` | `490` | `+1` corrupt OHLC `2024-06-25 09:15` (`H < O`) |
| `HDFCBANK` | `NSE_EQ|INE040A01034` | `INCOMPLETE` | `92,127` | `3` | `490` | `+1` corrupt OHLC `2024-06-25 09:15` (`L > O`) |
| `ICICIBANK` | `NSE_EQ|INE090A01021` | `INCOMPLETE` | `92,127` | `3` | `490` | `+1` corrupt OHLC `2024-06-25 09:15` (`L > O`) |
| `INFY` | `NSE_EQ|INE009A01021` | `INCOMPLETE` | `92,128` | `3` | `1,077` | `+588` legacy `cas_eligible_status` replay diffs |
| `KOTAKBANK` | `NSE_EQ|INE237A01036` | `INCOMPLETE` | `92,128` | `1` | `489` | `293` unassessed CAS + `196` special-session |
| `LT` | `NSE_EQ|INE018A01030` | `INCOMPLETE` | `92,128` | `1` | `489` | `293` unassessed CAS + `196` special-session |
| `RELIANCE` | `NSE_EQ|INE002A01018` | `INCOMPLETE` | `92,119` | `2` | `1,077` | `-9` bars `2023-07-20` demerger; `+588` legacy replay diffs |
| `SBIN` | `NSE_EQ|INE062A01020` | `INCOMPLETE` | `92,128` | `2` | `489` | `293` unassessed CAS + `196` special-session |
| `TCS` | `NSE_EQ|INE467B01029` | `INCOMPLETE` | `92,128` | `2` | `489` | `293` unassessed CAS + `196` special-session |

*(All 10 reports carry `expected_bar_count=0`, `missing_expected_bar_count=0` because no unified verified 2022–2027 calendar snapshot or verified lifecycle JSON was supplied; every unverified date remains honestly blocked rather than assumed complete.)*

## 5. Empirical F7 Corporate-Action Checks (Verified Facts vs Unconfirmed)

| Symbol | Event | Ex-Date | Pre-Close External Ref (Search) | Upstox V3 Pre-Close (5m last) | Upstox V3 Ex-Date Open | Empirical Result |
|---|---|---|---|---:|---:|---|
| `KOTAKBANK` | `5:1` Split | `2026-01-14` | `₹2,132.00` (`÷5 = ₹426.40`) | `₹426.40` | `₹426.00` | Empirically back-adjusted (`0.00` diff) |
| `RELIANCE` | `1:1` Bonus | `2024-10-28` | `₹2,655.45` (`÷2 = ₹1,327.73`) | `₹1,328.15` | `₹1,337.00` | Empirically back-adjusted |
| `HDFCBANK` | `1:1` Bonus | `2025-08-26` | `₹1,964.10` (`÷2 = ₹982.05`) | `₹984.60` | `₹979.50` | Empirically back-adjusted |
| `RELIANCE` | Jio Financial Demerger | `2023-07-20` | — | `₹1,359.75` | `₹1,299.50` (`-4.43%`, `10:00` start) | **UNCONFIRMED** adjustment methodology |
| `HDFCBANK` | HDFC Ltd Merger | `2023-07-01` | — | `₹850.00` (`2023-06-30`) | `₹856.20` (`2023-07-03`) | **UNCONFIRMED** |
| `TCS` / `INFY` / `SBIN` / `LT` / `RELIANCE` | Cash Dividends (`2026`) | Various | — | Mixed small opens (`-₹24` to `+₹7.1`) | — | **UNCONFIRMED** (not proven adjusted or unadjusted) |

*(Zero `>10%` overnight gaps across all 10 symbols in 5 years. Retrospective revision timing cannot be proved from a single-day pull.)*

## 6. Deterministic Dataset Snapshot

- **Path (gitignored):** `data/manifests/dataset_snapshot_phase35_2022-01-01_2027-01-01_v2.json` (+ `.sha256` = `156c640f2c167a821c983f11a1914f390a3290c5f8d66bcfbbfddde1e0af8b60`, `TAMPER_EVIDENT_ONLY`; supersedes earlier `v1` artifact preserved untouched locally after fixing `unassessed_date_ranges` serialization from character lists to date-range strings)
- **Snapshot ID:** `snap_769348d21b933c51`
- **Snapshot Digest:** `769348d21b933c519fd22e0724b01e32d80e5e5bd79472a3b9d0b4709aa79e52`
- **Final Gate Status:** `BLOCKED` (`CALENDAR_INCOMPLETE`, 10× `INSTRUMENT_NOT_COMPLETE`, `LIFECYCLE_EVIDENCE_INCOMPLETE`, `OBSERVATION_REVISIONS_PRESENT(1176)`, `PROVIDER_PRICE_BASIS_UNCONFIRMED`, `TICK_SIZE_UNIT_UNCONFIRMED`)

## 7. Remaining Blockers to Close Data Truth Gate

1. Official Upstox written specification of `/v3/historical-candle` corporate-action adjustment policy (incl. dividends, mergers, demergers, retrospective revisions).
2. Complete 2022–2026 corporate-action register sourced from official NSE/issuer filings (Upstox API returns `2026`-only events).
3. Authoritative Upstox written unit specification for BOD `tick_size` (`rupees` vs `paise`).
4. Exhaustive annual NSE CMTR circular sweeps for `2022–2026`, direct PDF archival for ad-hoc 2024 circulars (`2024-01-22`, `2024-01-20`, `2024-03-02`, `2024-05-18`, `2024-11-20`), historical per-date CAS eligibility archive (`2026-08-03+`), and future `2027-10-29` Muhurat timing circular.
5. Archived SHA-256-verified official NSE/issuer listing & identity-change documents for the 10 watchlist symbols (plus founder decision if moving beyond fixed engineering sample to a survivorship-free universe).
6. Reconciliation of the 3 real corrupt `2024-06-25T09:15:00+05:30` vendor opening bars (`HDFCBANK`, `ICICIBANK`, `BHARTIARTL`) against official NSE trade/bhavcopy reference.

## 8. Final Quality Verification & CI

*(Populated in the final commit verification / PR update step once final commit SHA and exact-head CI run complete.)*

## 9. Safety & Scope Confirmations

- Zero Phase 4+ code, zero trading signals, zero backtesting, zero ML/DL/RL training, zero broker orders, zero live trading.
- Zero credentials, `.env`, tokens, or private Upstox `data/` committed to Git.
- PR #8 remains Draft and unmerged; Issue #7 remains open.
