# Phase 4 Engineering Checkpoint (`feat/phase-4-signal-engine`)

Date: `2027-01-02` (`Asia/Kolkata`)
Repository: `adrsh-raj/fuzzy-journey`
Worktree: `/home/kali/Videos/fuzzy-journey-phase4`
Branch: `feat/phase-4-signal-engine`
Stacked Base Commit: `47278915ed999aa4a5dc567cddcc25923aabfa18` (`feat/nifty50-ingest-engine`, Draft PR #9, CI run [`53316740880`](https://github.com/adrsh-raj/fuzzy-journey/actions/runs/53316740880) `success`)
Prior Phase 4 Commit: `5180a5635e35dfd3c9af70998c3b1e2eed8082d7` (Draft PR #10, CI run [`53318793420`](https://github.com/adrsh-raj/fuzzy-journey/actions/runs/53318793420) `success`, `343 passed`)
Current Batch: Independent Code Review Remediation (`P1` × 3 + `P2` + Additional Validation)

## Status Summary (Strictly Separated)

- **CI / Build Status:** Local QA `PASS` (`348 passed`, `96` Ruff/MyPy files, `45` wheel-imported modules). Exact-head GitHub Actions CI pending commit/push/dispatch.
- **Independent Code-Review Fixes:** Implemented and verified locally (details below).
- **Phase 4 Completeness:** **NOT complete** — default rules remain `DRAFT_UNAPPROVED` / disabled; no founder-approved strategy thresholds exist; no Phase 4 CLI runner is wired to private canonical DBs; confidence remains `NOT_CALIBRATED` / `None`.
- **Data Truth Status (`G0`–`G10`):** **`BLOCKED`** (`G4 FAIL`, `G9 PENDING`; `calendar_complete=false`).

## Preserved Repository & Runtime State

- **PR #8** (`base=main`, `head=fix/e2e-audit-hardening`, `b2fbade745623c2cc021bf1a8bb5d3c300fc0c21`): `OPEN`, `DRAFT`, unmerged (untouched).
- **PR #9** (`base=fix/e2e-audit-hardening`, `head=feat/nifty50-ingest-engine`, `47278915ed999aa4a5dc567cddcc25923aabfa18`): `OPEN`, `DRAFT`, unmerged (untouched).
- **PR #10** (`base=feat/nifty50-ingest-engine`, `head=feat/phase-4-signal-engine`): `OPEN`, `DRAFT`, unmerged.
- **Issue #7**: `OPEN` (untouched).
- **Private canonical DBs & `.env`**: untouched; zero raw data, SQLite DBs, or secrets committed.
- **Daily systemd timer**: `fuzzy-journey-nifty50-daily.timer` remains `enabled` (`Sun 2027-01-03 16:15:09 IST` weekend no-op); `G9` awaits `Mon 2027-01-04` close.

## Independent Code-Review Fixes Applied

1. **P1 — Active Signal Lifecycle (`src/fuzzy_journey/signals/engine.py`, `models.py`):**
   - Single-active-setup invariant enforced; an active setup can never be silently overwritten or orphaned.
   - Evaluates current-bar candidate action before closing or deduplicating prior active setup.
   - Deterministic closure priority: (1) firewall failure (`PRIOR_SETUP_INVALIDATED_DQ_FIREWALL`), (2) enabled rule invalidation breaches (`ema_alignment` / `vwap_anchor` / `rsi`), (3) opposite-direction setup (`PRIOR_SETUP_INVALIDATED_OPPOSITE_SETUP`), (4) completed-bar expiry (`PRIOR_SETUP_EXPIRED`).
   - Same-direction continuation deduplicates explicitly to `WAIT` (`ACTIVE_SETUP_CONTINUATION_DEDUPLICATED`, `active_setup_signal_id=<prior>`, `supersedes_signal_id=None`) without resetting expiry clock or anchor.
   - Pre-commit orphan-prevention guard verifies any replaced active setup has a closing `invalidated`/`expired` event in `staged_events`.
2. **P1 — Strict 5-Minute Contract (`src/fuzzy_journey/signals/models.py`, `firewall.py`, `engine.py`, `store.py`):**
   - Added `validate_five_minute_bar_contract()` enforcing `interval == "5m"`, `bar_end_utc - bar_start_utc == 300s`, 5-minute UTC grid alignment, `available_at_utc == bar_end_utc`, and IST `exchange_local_date`/`exchange_local_time` consistency.
   - Enforced in `SignalEngine.evaluate_bar`, `evaluate_data_quality_firewall`, `SignalRecord.__post_init__`, and SQLite `CHECK` constraints (`interval='5m'`, 300s duration, `signal_timestamp_utc=bar_end_utc`).
3. **P1 — Signal Identity (`src/fuzzy_journey/signals/models.py`, `config.py`):**
   - Bumped `SIGNAL_SCHEMA_VERSION = "1.1"` and `SIGNAL_ENGINE_VERSION = "1.1"`.
   - Replaced partial hash with `compute_signal_id()` + `build_signal_record()` hashing the **complete canonical JSON event payload** (all immutable fields except `signal_id`, incl. `data_watermark_utc`, `input_dataset_fingerprint`, `input_features` incl. `close_price`, `firewall_passed`, `reason_codes`, `explanation` incl. `blocking_reason_codes`, `invalidation_conditions`, `confidence`, `supersedes_signal_id`, and `active_setup_signal_id`) with `allow_nan=False`.
   - `SignalRecord.__post_init__` recomputes and rejects any mismatched/tampered `signal_id`.
4. **P2 — Durable Append-Only Signal Store (`src/fuzzy_journey/signals/store.py`):**
   - Verified `ARCHITECTURE.md` lines 63 and 172 mandate a downstream *Signal & Evidence Store*.
   - Added modular `SignalStore` protocol and `SQLiteSignalStore` (`SIGNAL_STORE_SCHEMA_VERSION = "1.0"`): dedicated DB path (never touches canonical candle DBs), `WAL`, `synchronous=FULL`, `foreign_keys=ON`, `CHECK` constraints, `BEFORE UPDATE`/`BEFORE DELETE` append-only triggers on `signal_runs` and `signal_events`, `BEGIN IMMEDIATE`/`COMMIT`/`ROLLBACK` atomicity, `dry_run=True`, idempotent replay, collision/linkage rejection, and `verify_integrity()`.
   - Kept `SignalEngine` pure and decoupled from disk I/O (honestly documented as in-memory accumulator; `SQLiteSignalStore` provides durability).
   - Exported store symbols from `fuzzy_journey.signals`; added `fuzzy_journey.signals.store` to `tests/unit/test_imports.py` and `.github/workflows/ci.yml` (`44` → `45` packaged modules).
5. **Additional Validation (`engine.py`, `tests/unit/test_phase4_signals.py`, `docs/PHASE_4_SIGNAL_RULE_SPEC.md`):**
   - Non-finite `close_price` (`NaN`, `±inf`) plus `0`, negatives, `bool`, and non-numeric values now raise `SignalInputError`.
   - Disabled optional indicators (`require_ema_alignment=False`, `require_price_vs_vwap_proxy=False`) are now genuinely optional in missing-input checks, predicates, and invalidation conditions.
   - Regression tests added for repeated BUY/SELL deduplication, expiry-then-reopen, DQ-invalidation closure, opposite-setup invalidation, orphan check across full ledger, strict 5m contract violations, atomicity after every invalid input, full-provenance `signal_id` distinctness & tampering rejection, SQLite append-only triggers/idempotency/collisions/orphan rollback/CHECK constraint, and lifecycle replay + prefix invariance.

## Local Verification (Pre-Commit)

- `ruff format --check src tests scripts`: `96 files already formatted`
- `ruff check src tests scripts`: `All checks passed!`
- `MYPYPATH=src mypy src tests scripts`: `Success: no issues found in 96 source files`
- `PYTHONPATH=src pytest -q`: `348 passed in 3.83s`
- `uv build` + isolated Python 3.11 wheel install + `py.typed`: `All 45 packaged modules imported successfully from built wheel.`
- `git diff --check`: exit `0`; secret scan: `SECRET_SCAN_OK`.

## Remaining Phase 4 Limitations

- No approved rule configuration or strategy thresholds (`default_draft_rule_config()` stays `DRAFT_UNAPPROVED` / `enabled=False`).
- No Phase 4 evaluation CLI wired to private canonical databases (intentionally deferred while Data Truth is `BLOCKED`).
- `expiry_bars` counts completed evaluated bars; `expires_after_bar_start_utc` is the nominal 5m wall-clock slot assuming contiguous 5m bars.
- Confidence remains `None` (`NOT_CALIBRATED`) with no independent calibration artifact.
- `SQLiteSignalStore` verifies internal SHA-256 content addressing (tamper-evidence, not cryptographic signature / origin attestation).
- Single-instrument engine instance only; cross-symbol portfolio/universe orchestration is out of scope.

## Data Truth Status (`G0`–`G10`) — Unchanged

- `G0` Safe baseline: `PASS`
- `G1` Calendar evidence: `PASS`
- `G2` Calendar semantics: `PASS` (`calendar_complete=false`; `1,638` `PARTIAL` dates)
- `G3` Historical universe: `PASS` (`2022-01-01..2022-03-30` baseline `PARTIAL`)
- `G4` Missing data: **`FAIL`** (`HDFC Ltd` `28,287`, `2022-03-07 09:30` `49`, `2024-06-25 09:15` `5` quarantined, `4` pending spin-off listing circulars for `JIOFIN`/`ITCHOTELS`/`TMCV`/`KWIL`)
- `G5` Extra / quarantine: `PASS` (dispositioned; 5 quarantined excluded)
- `G6` Audit reproducibility: `PASS`
- `G7` Database integrity: `PASS` (`v1`/`v2` untouched)
- `G8` Daily engine: `PASS`
- `G9` Live fresh-session ingestion: **`PENDING`** (`Mon 2027-01-04` close)
- `G10` CI / package (PR #9): `PASS` (run `53316740880` on `4727891`)

## Next Commands

1. Stage, commit, and push review-remediation changes to `origin/feat/phase-4-signal-engine` (do not amend `5180a56`).
2. Dispatch `ci.yml` on `feat/phase-4-signal-engine`, watch completion, inspect exact CI logs.
3. Post review-fix + exact-head CI evidence comment on Draft PR #10 (keep PR #8/#9/#10 Draft/unmerged, Issue #7 OPEN).
4. Execute `G9` after Monday `2027-01-04` `16:15 IST` NSE close.
