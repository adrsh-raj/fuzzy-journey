# Phase 3.5 Closeout Report — Data Truth Gate (Reconciled on `02732ef` + `0992eea`)

- **Milestone:** Phase 3.5 — Data Truth Gate Before Any Backtesting ([Issue #7](https://github.com/adrsh-raj/fuzzy-journey/issues/7))
- **PR:** [#8 — fix/e2e-audit-hardening](https://github.com/adrsh-raj/fuzzy-journey/pull/8) (open, **Draft**, **unmerged**)
- **Date (UTC):** `2027-01-02`
- **Reconciled From:** Remote PR HEAD `02732efc0da1e5d1624253b473f44cdec722e22d` (CI run [53261884441](https://github.com/adrsh-raj/fuzzy-journey/actions/runs/53261884441), `309 passed`). Earlier references to `79ca494f4a88299332dab8f14a89f1e4c86c540b`, `306 passed`, and snapshots `v1`/`v2` are **historical only**.
- **Code Commit:** `0992eea6f1c63a153712c6ff7ad0e26a1df2555a` (`11` files, `+2290/-70`).

## 1. Overall Verdict (Partial-Close Rule)

- **`ENGINEERING_IMPLEMENTATION: PASS`**
- **`DATA_TRUTH_GATE: BLOCKED`**
- **Verdict:** **`ENGINEERING COMPLETE / DATA GATE BLOCKED`**

Issue #7 MUST remain open and PR #8 MUST remain Draft/unmerged until the external evidence blockers in Section 7 are resolved or formally waived by the founder.

## 2. Work Package & Findings Matrix (F5–F12 + Reconciliation A–H)

| Item | Status | Evidence |
|---|---|---|
| **F5 / WP A & G** — Replay identity & fresh DB rebuild | **PASS** | `02732ef` excluded current BOD `cas_eligible_status` from `replay_equivalence_map()` and split metadata-only vs material revisions. Fresh calendar-matched rebuild (`fuzzy_journey_v2_replay02732ef_cal.sqlite3`, old DB untouched) cut `observation_revisions` and `SOURCE_VALUE_CONFLICT` from `1,176` → `0` while preserving all `1,176` duplicate deliveries as `canonical_observations` (`identical_delivery`, `612` distinct raw SHA-256s). |
| **F6 / WP B** — Retrieval watermark end-to-end | **PASS** | Strict timezone-aware UTC watermark checks across `normalizer.py`, `upstox.py`, and `pipeline.py` (covered by `test_phase35_data_truth.py`). |
| **F7 / WP C & E** — Corporate actions & register wiring | **PASS (code) / BLOCKED (official docs & 2022–2025 history)** | Added `src/fuzzy_journey/data/corporate_actions/register.py` and wired `--corporate-action-register` into snapshot CLI with `16` archived `2026` events (`14` cash div, `1` special div, `1` `KOTAKBANK` `1:5` split; `0` verified; `coverage_complete=false`; register SHA `f2b68e7b70731ce4f61648c563405429216527457f176f1b1edd93f33eafd621`). Live 5m V3 windows indicate empirical back-adjustment for splits/bonuses — do NOT double-adjust — while official docs remain silent. |
| **F8 / WP D** — Overnight vs intraday risk (`v1.5`) | **PASS** | `and not opening_gap` guard on `overnight_gap_return` (verified in unit tests and real `RELIANCE` pre-CAS run). |
| **F9 / WP E** — Same-slot relative volume (`v1.5`) | **PASS** | Keyed by `session_class:slot_regime:HH:MM` with sample count and diagnostic labels. |
| **F10 / WP F & C** — Composite multi-year calendars | **PASS (code) / BLOCKED (coverage)** | Added `CompositeCalendarResolver` (`calendar.py`), structural `CalendarView` (`completeness.py`), and repeatable `--calendar-snapshot` CLI flags. Live snapshot v3 resolved `2022–2027`, superseded `nse_cm_2026_v1` with `nse_cm_2026_v2`, and surfaced `2023-06-28` vs `2023-06-29` Bakri Id revision gap (`CMTR/54757` Dec 2022 listed `2023-06-28`, raw Upstox shows `75` bars on `2023-06-28` and `0` on `2023-06-29`). |
| **F12 / WP G & F** — Manifest audit & trust boundary | **PASS** | Added zero-silent-skip `audit_manifest_directory()` in `snapshot.py`. Live `strict` exited `2` rejecting the `2` unsigned legacy `2026-12-01..2026-12-10` manifests (`612` tamper-evident accepted). Live `allow-unsigned-legacy` accepted `614`, labeled `MIXED_TAMPER_EVIDENT_AND_UNSIGNED_LEGACY`, and blocked with `UNSIGNED_LEGACY_MANIFESTS_PRESENT(2)`. |
| **A** — Watchlist vs BOD master resolver | **PASS** | Earlier `step 1640` exit `1` was a Python 3.11 f-string backslash `SyntaxError` in an inline command, not a `master.py` bug. Both `NSE_2026-12-31.json.gz` (`0a809860...`) and `NSE_2027-01-02.json.gz` (`335a8a58...`) resolve `10/10` uniquely. |
| **B** — Verified 610-chunk backfill (read-only) | **PASS** | `610` unique chunks (`10 × 61`, `2022-01-01..2027-01-01`), `0` duplicates, `0` gaps/overlaps, `610/610` `SUCCEEDED` (`608` `INITIAL_DELIVERY`, `2` `IDENTICAL_DELIVERY`), `610` unique raw SHA-256s, `60,938,855` bytes, `926,161` raw rows, `0` sidecar/SHA/count/key/date mismatches. `4` unreferenced manifests explicitly explained. |
| **D / WP H** — Lifecycle registry wiring | **PASS (code) / BLOCKED (source provenance)** | Added `src/fuzzy_journey/data/instruments/lifecycle.py`. `10` watchlist entries bound 1-to-1 as `verified=false`, `listing_date=null` (`fixed_engineering_sample_not_survivorship_free`). |
| **WP I** — Tick-size units | **BLOCKED (`unconfirmed`)** | Live `2026-12` increments corroborate paise (`5.0→0.05`, `10.0→0.10`), but Upstox docs omit units. |
| **H / WP J** — Snapshot v3 & independent digest check | **PASS (snapshot; gate `BLOCKED`)** | `snap_9e328984e97396ef` independently verified (sidecar SHA-256, recomputed semantic digest, and JSON types incl. `unassessed_date_ranges` as `list[str]`). |

## 3. Canonical DB v2 Rebuild Comparison (Old DB Preserved Untouched)

| Metric | Old DB (`fuzzy_journey.sqlite3`) | New DB (`fuzzy_journey_v2_replay02732ef_cal.sqlite3`) |
|---|---:|---:|
| File size (bytes) | `1,015,169,024` (mtime_ns `1798870914021405980`, unchanged) | `1,012,985,856` |
| `canonical_candles` | `921,268` | `921,268` |
| `canonical_observations` | `921,268` (`initial_delivery`) | `922,444` (`921,268` `initial_delivery` + `1,176` `identical_delivery`) |
| Distinct `source_raw_sha256` in obs | — | `612` (`610` backfill + `2` legacy) |
| `observation_revisions` | `1,176` (`["cas_eligible_status"]`) | **`0`** |
| `SOURCE_VALUE_CONFLICT` quarantine | `1,176` | **`0`** |
| `UNCONFIRMED_CAS_WINDOW_NOT_ASSESSED` | `2,970` | `2,970` (`2,930 + 40` legacy) |
| `OUTSIDE_REGULAR_SESSION` | `1,960` | `1,960` |
| Real OHLC anomalies (`LOW_ABOVE` / `HIGH_BELOW`) | `2` / `1` | `2` / `1` (all `2024-06-25T09:15:00+05:30`) |
| `quarantine_records` total | `6,109` | **`4,933`** |

*(An additional no-calendar rebuild `fuzzy_journey_v2_replay02732ef_full.sqlite3` produced `920,048` candles and `3,180` `OUTSIDE_REGULAR_SESSION`, revealing the `2023-06-28` vs `2023-06-29` Bakri Id calendar discrepancy.)*

## 4. Per-Instrument Completeness (Snapshot v3, Multi-Year Composite Calendar)

| Symbol | Instrument Key | Status | Expected (Verified Windows) | Observed Valid | Missing | Zero-Vol | Quarantined (Unique Slot) | Unassessed Range |
|---|---|---|---:|---:|---:|---:|---:|---|
| `AXISBANK` | `NSE_EQ|INE238A01034` | `INCOMPLETE` | `7,679` | `92,128` | `0` | `1` | `489` | `2022-01-01..2027-01-01` |
| `BHARTIARTL` | `NSE_EQ|INE397D01024` | `INCOMPLETE` | `7,679` | `92,127` | `0` | `1` | `490` | `2022-01-01..2027-01-01` |
| `HDFCBANK` | `NSE_EQ|INE040A01034` | `INCOMPLETE` | `7,679` | `92,127` | `0` | `3` | `490` | `2022-01-01..2027-01-01` |
| `ICICIBANK` | `NSE_EQ|INE090A01021` | `INCOMPLETE` | `7,679` | `92,127` | `0` | `3` | `490` | `2022-01-01..2027-01-01` |
| `INFY` | `NSE_EQ|INE009A01021` | `INCOMPLETE` | `7,679` | `92,128` | `0` | `3` | `489` | `2022-01-01..2027-01-01` |
| `KOTAKBANK` | `NSE_EQ|INE237A01036` | `INCOMPLETE` | `7,679` | `92,128` | `0` | `1` | `489` | `2022-01-01..2027-01-01` |
| `LT` | `NSE_EQ|INE018A01030` | `INCOMPLETE` | `7,679` | `92,128` | `0` | `1` | `489` | `2022-01-01..2027-01-01` |
| `RELIANCE` | `NSE_EQ|INE002A01018` | `INCOMPLETE` | `7,679` | `92,119` | `0` | `2` | `489` | `2022-01-01..2027-01-01` |
| `SBIN` | `NSE_EQ|INE062A01020` | `INCOMPLETE` | `7,679` | `92,128` | `0` | `2` | `489` | `2022-01-01..2027-01-01` |
| `TCS` | `NSE_EQ|INE467B01029` | `INCOMPLETE` | `7,679` | `92,128` | `0` | `2` | `489` | `2022-01-01..2027-01-01` |

*(Per-symbol `quarantined_record_count` deduplicates by `bar_start_utc`, so the `40` legacy `2026-12-01..2026-12-10` rows for `RELIANCE` and `INFY` collapse onto the same `20` timestamps each; total DB rows in `quarantine_records` = `4,933`.)*

## 5. Empirical F7 Corporate-Action Checks (Verified vs Unconfirmed)

- **Empirically back-adjusted in Upstox V3 5m bars (do NOT double-adjust):** `KOTAKBANK` `5:1` split (`2026-01-14`, V3 pre-close `₹426.40` vs search-ref `₹2,132.00 ÷ 5 = ₹426.40`), `RELIANCE` `1:1` bonus (`2024-10-28`, `₹1,328.15` vs search-ref `₹2,655.45 ÷ 2 = ₹1,327.73`), `HDFCBANK` `1:1` bonus (`2025-08-26`, `₹984.60` vs search-ref `₹1,964.10 ÷ 2 = ₹982.05`).
- **Unconfirmed:** Official Upstox V3 written adjustment specification, dividends, demergers (`RELIANCE`/Jio `2023-07-20`), mergers (`HDFCBANK`/`HDFC` `2023-07-01`), retrospective revision timing, and 2022–2025 corporate-action history (Upstox API returns `2026`-only events).

## 6. Deterministic Dataset Snapshot v3 (Gitignored)

- **Path:** `data/manifests/dataset_snapshot_phase35_2022-01-01_2027-01-01_v3.json` (`v1` and `v2` preserved untouched)
- **Sidecar SHA-256:** `631fd9065dff851c2277ec6b5b449c3d72eeafc2e1e784e0ca1ea8afcb499aef`
- **Snapshot ID:** `snap_9e328984e97396ef`
- **Snapshot Digest:** `9e328984e97396ef312bee3dd7f3f31ef291f09e52a87cf7cf468bdb19d6d541`
- **Schema Version:** `1.1`
- **Source Commit SHA:** `0992eea6f1c63a153712c6ff7ad0e26a1df2555a`
- **Superseded Calendar Versions:** `["nse_cm_2026_v1"]`
- **Integrity Status:** `MIXED_TAMPER_EVIDENT_AND_UNSIGNED_LEGACY` (`612` tamper-evident + `2` unsigned legacy, `0` rejected, `0` silent skips)
- **Final Gate Status:** `BLOCKED` (`CALENDAR_INCOMPLETE`, `CORPORATE_ACTION_COVERAGE_INCOMPLETE`, 10× `INSTRUMENT_NOT_COMPLETE:*:INCOMPLETE`, `LIFECYCLE_UNVERIFIED`, `PROVIDER_PRICE_BASIS_UNCONFIRMED`, `TICK_SIZE_UNIT_UNCONFIRMED`, `UNSIGNED_LEGACY_MANIFESTS_PRESENT(2)`)

## 7. Remaining External Blockers to Close Data Truth Gate

1. Official Upstox written `/v3/historical-candle` corporate-action adjustment specification (incl. dividends, mergers, demergers, retrospective revisions).
2. Complete 2022–2026 official NSE/issuer corporate-action register (Upstox API returns `2026`-only events).
3. Authoritative Upstox written unit specification for BOD `tick_size` (`rupees` vs `paise`).
4. Exhaustive annual NSE CMTR circular sweeps (2022–2026), including the **revising 2023 Bakri Id circular** (`2023-06-28` vs `2023-06-29`), ad-hoc 2024 circulars (`2024-01-22`, `2024-01-20`, `2024-03-02`, `2024-05-18`, `2024-11-20`), per-date historical CAS eligibility archive (`2026-08-03+`), and future `2027-10-29` Muhurat timings circular.
5. Archived SHA-256-verified official NSE/issuer listing & identity-change documents for the 10 watchlist symbols (plus universe-policy decision if moving beyond a fixed engineering sample).
6. Reconciliation of the `3` real corrupt `2024-06-25T09:15:00+05:30` vendor opening bars (`HDFCBANK`, `ICICIBANK`, `BHARTIARTL`) against official NSE trade/bhavcopy reference.
7. Decision on the `2` legacy unsigned `2026-12-01..2026-12-10` manifests if `strict`-only lineage is required (currently explicitly audited & flagged via `UNSIGNED_LEGACY_MANIFESTS_PRESENT(2)`).

## 8. Final Verification & Safety Confirmations

- Code commit `0992eea6f1c63a153712c6ff7ad0e26a1df2555a` passed `ruff format --check` (`75` files), `ruff check`, strict `mypy` (`75` source files), `pytest -q` (`316 passed in 2.96s`), `uv build`, and isolated Python 3.11 wheel import (`47` submodules + `py.typed`). Exact-head GitHub Actions CI URL is recorded on PR #8 and in the final handoff report (avoiding an un-CI'd post-green doc commit).
- Zero Phase 4+ code, zero signals, zero backtesting, zero ML/DL/RL training, zero broker orders, zero live trading, zero credentials or private `data/` committed.
- PR #8 remains Draft and unmerged; Issue #7 remains open.
