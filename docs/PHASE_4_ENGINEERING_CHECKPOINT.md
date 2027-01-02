# Phase 4 Engineering Checkpoint (`feat/phase-4-signal-engine`)

Date: `2027-01-02` (`Asia/Kolkata`)
Repository: `adrsh-raj/fuzzy-journey`
Worktree: `/home/kali/Videos/fuzzy-journey-phase4`
Branch: `feat/phase-4-signal-engine`
Stacked Base Commit: `47278915ed999aa4a5dc567cddcc25923aabfa18` (`feat/nifty50-ingest-engine`, Draft PR #9, CI run [`53316740880`](https://github.com/adrsh-raj/fuzzy-journey/actions/runs/53316740880) `success`)

## Status Summary (Strictly Separated)

- **Phase 4 Engineering Status:** `PASS` (local QA green; pending commit, push, Draft stacked PR creation, and exact-head GitHub Actions CI run).
- **Data Truth Status (`G0`–`G10`):** **`BLOCKED`** (`G4 FAIL`, `G9 PENDING`; `calendar_complete=false`).
  - Phase 4 engineering authorization does **not** certify NIFTY 50 historical data completeness.
  - All unapproved strategy configs remain disabled by default (`DRAFT_UNAPPROVED`, `enabled=False`, thresholds `None`).
  - Mandatory fail-closed data-quality firewall runs before every rule evaluation and emits `NO TRADE` with machine-readable reason codes on any blocked/partial/unconfirmed/quarantined/stale/unverified input.

## Preserved Repository & Runtime State

- **PR #8** (`base=main`, `head=fix/e2e-audit-hardening`, `b2fbade745623c2cc021bf1a8bb5d3c300fc0c21`): `OPEN`, `DRAFT`, unmerged (untouched).
- **PR #9** (`base=fix/e2e-audit-hardening`, `head=feat/nifty50-ingest-engine`, `47278915ed999aa4a5dc567cddcc25923aabfa18`): `OPEN`, `DRAFT`, unmerged (untouched).
- **Issue #7**: `OPEN` (untouched).
- **Other 4 worktrees**: untouched (`/home/kali/Videos/fuzzy-journey`, `/home/kali/Videos/fuzzy-journey-nifty50`, `/home/kali/Videos/fuzzy-journey-pr8-02732ef`, `/home/kali/Videos/fuzzy-journey-pr8-work`).
- **Private canonical DBs & `.env`**: untouched; zero raw data, SQLite DBs, or secrets committed.
- **Daily systemd timer**: `fuzzy-journey-nifty50-daily.timer` remains `enabled`, `active (waiting)`, next trigger `Sun 2027-01-03 16:15:09 IST` (weekend closed-date no-op); `G9` live fresh-session test awaits `Mon 2027-01-04` close.

## Scope Implemented in This Batch

1. **G10 Documentation Inconsistency Closed (`docs/NIFTY50_DATA_TRUTH_GATE_REPORT.md`):**
   - Recorded CI run `53316740880` (job `165115927459`, `completed` / `success`) on exact commit `47278915ed999aa4a5dc567cddcc25923aabfa18` (`336 passed`, `90` mypy files, `40` wheel-imported modules).
   - Kept on stacked branch `feat/phase-4-signal-engine` so PR #9 remains pinned untouched at `47278915ed999aa4a5dc567cddcc25923aabfa18` without rewriting commits.
2. **Phase 4 Signal Engine (`src/fuzzy_journey/signals/`):**
   - `config.py`: `SignalRuleConfig`, `default_draft_rule_config` (`DRAFT_UNAPPROVED`, `enabled=False`, thresholds `None`), code-controlled versions, deterministic `config_hash`.
   - `models.py`: `DataQualityContext`, `InvalidationCondition`, `ConfidenceAssessment` (rejects uncalibrated confidence values), `SignalExplanation`, `SignalRecord`, `SignalBatchSummary`, `SignalBatchResult`, `compute_replay_digest`, `parse_utc_iso_strict`.
   - `firewall.py`: `FirewallResult`, `evaluate_data_quality_firewall` covering data-truth gate status, completed-bar/staleness watermark, session/calendar/schedule ambiguity, post-CAS eligibility, incomplete/missing expected bars & intraday gaps, burn-in readiness, corrupt/quarantined observations, unhandled corporate actions & price basis, membership verification, provenance verification, and caller-supplied extra blocking codes.
   - `engine.py`: `SignalEngine`, `evaluate_signal_batch` — atomic compute-then-commit evaluation, `BUY SETUP` / informational-only `SELL SETUP` / `WAIT` / `NO TRADE`, completed 5m bars only, `forming` / `confirmed` / `invalidated` / `expired` states, immutable closed-bar ledger linked via `supersedes_signal_id`, deterministic replay & prefix no-lookahead.
   - `__init__.py`: public exports for the signal package.
3. **Rule Specification & Import/CI Wiring:**
   - `docs/PHASE_4_SIGNAL_RULE_SPEC.md`: draft unapproved rule spec, formulas, firewall reason codes, invalidation/expiry, confidence policy.
   - `tests/unit/test_phase4_signals.py`: tests draft-disabled default, confidence calibration guard, firewall failure modes, setup/informational-sell/wait/forming/invalidation/expiry/immutability/atomicity, deterministic replay, and prefix no-lookahead.
   - `tests/unit/test_imports.py`: moved `fuzzy_journey.signals` out of `PLACEHOLDER_MODULES`, added 4 new `signals.*` submodules to `PACKAGE_MODULES`.
   - `src/fuzzy_journey/__init__.py`: updated docstring only (`PHASE` left unchanged).
   - `.github/workflows/ci.yml`: expanded wheel import smoke check from `40` to `44` packaged modules.
4. **Parallel Data-Truth Prep:**
   - `docs/HDFC_LICENSED_PROVIDER_REQUIREMENTS.md`: requirements and candidate criteria for delisted `HDFC Ltd` (`INE001A01036`) 5m history (zero `HDFCBANK` substitution, zero paid procurement).
   - `docs/evidence/spos/`: downloaded, hashed, and visually inspected all 4 parent-stock NSE SPOS circulars:
     - `CMTR57524.pdf` (`RELIANCE`, `2023-07-20 09:00–10:00 IST`, `96,305` B, `sha256=4f1a12981ca800a4931e93c7c51fd586aba5e9aaff2741abe6a7684ede4f4e19`)
     - `CMTR65845.pdf` (`ITC`, `2025-01-06 09:00–10:00 IST`, `95,748` B, `sha256=2d9929a812cbbca61654b714e8a610d041af9006b5760204b8dc382ff0bfc45d`)
     - `CMTR70614.pdf` (`TATAMOTORS`, `2025-10-14 09:00–10:00 IST`, `127,989` B, `sha256=db22d8826b49cf1466b42be6727cfe17b05b1c7eef6d515aaf15dd587833fad9`)
     - `CMTR71508.pdf` (`HINDUNILVR`, `2025-12-05 09:00–10:00 IST`, `128,356` B, `sha256=e4929592b7b51ad182fc990a3431a5736dae98248a58d4a80ac67c2064e52b9e`)
   - Updated `docs/SOURCE_EVIDENCE_REGISTER.md` with exact URLs, publication dates, UTC retrieval timestamps, SHA-256 digests, and verified contents.
   - Expected continuous-session denominators remain **unchanged** until the 4 spin-off listing circulars (`JIOFIN 2023-08-21`, `ITCHOTELS 2025-01-29`, `TMCV 2025-11-12`, `KWIL 2026-02-16`) are also archived and inspected.

## Local Verification (Pre-Commit)

- `ruff format --check src tests scripts`: `95 files already formatted` (exit `0`).
- `ruff check src tests scripts`: `All checks passed!` (exit `0`).
- `MYPYPATH=src mypy src tests scripts`: `Success: no issues found in 95 source files` (exit `0`).
- `PYTHONPATH=src pytest -q`: `343 passed in 4.14s` (exit `0`; up from `336`).
- `uv build` + isolated Python 3.11 wheel install + `py.typed` check: `All 44 packaged modules imported successfully from built wheel.` (exit `0`).
- `git diff --check`: exit `0` (clean after trimming 2 trailing spaces in `docs/NIFTY50_DATA_TRUTH_GATE_REPORT.md`).
- Secret scan across diff and untracked non-PDF files: `SECRET_SCAN_OK`.

## Unresolved Risks & Remaining Data-Truth Blockers

- `HDFC Ltd` (`INE001A01036`): `28,287` missing 5m slots (`378` trading days); unavailable on Upstox V3/V2. Requires owner decision (licensed commercial provider or signed scope exception).
- `2022-03-07 09:30:00`: `49` equity slots omitted by Upstox V3 — unresolved gap.
- `2024-06-25 09:15:00`: `5` corrupt OHLC rows — retained in quarantine.
- SPOS / demerger listing open (`58` slots): 4 parent-stock SPOS circulars archived; 4 spin-off listing circulars (`JIOFIN`, `ITCHOTELS`, `TMCV`, `KWIL`) still pending before denominator adjustment.
- `calendar_complete=false` across all 6 years (`1,638` `PARTIAL` dates); `2022-01-01..2022-03-30` membership baseline `PARTIAL`; historical per-date CAS eligibility, corporate-action policy/history, and `tick_size` unit remain unconfirmed/partial.
- `G9` live fresh-session insertion + repeat-run idempotency test: `PENDING` Monday `2027-01-04` NSE close.

## Hard Prohibitions Verified

- Zero Phase 5 / backtesting, ML, paper trading, broker orders, or live signal deployment.
- Zero PR merges, zero destructive Git commands, zero `.env` or DB mutations, zero private data committed.

## Exact Next Commands

1. Stage & commit scoped files on `feat/phase-4-signal-engine`, push normally to `origin`.
2. Open Draft stacked PR (`base=feat/nifty50-ingest-engine`, `head=feat/phase-4-signal-engine`).
3. Manually dispatch `ci.yml` on `feat/phase-4-signal-engine`, wait for completion, inspect job logs, and comment exact CI evidence on the new Draft PR.
4. Execute `G9` after Monday `2027-01-04` `16:15 IST` NSE close.
