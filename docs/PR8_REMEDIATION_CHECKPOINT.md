# PR #8 Remediation Checkpoint

**Purpose:** Durable resume point for the independent end-to-end remediation of the correctness findings in PR #8. Update this file after each completed remediation stage and before any long-running or risky operation.

## Repository and scope

- Repository: `adrsh-raj/fuzzy-journey`
- PR: [#8 — fix/e2e-audit-hardening](https://github.com/adrsh-raj/fuzzy-journey/pull/8)
- Working branch: `fix/e2e-audit-hardening`
- PR base: `main`
- Baseline head when this checkpoint was opened: `2caa263408deb02378aef5be240c1496b7b38e7e`
- PR status at baseline: open, Draft, unmerged.
- Phase boundary: authorized work is limited to correcting the identified PR #8 data-integrity/completeness findings. No Phase 4+, no signal generation, backtesting, ML, paper/live trading, broker orders, or production data acquisition.
- Do not merge PR #8 or mark it ready for review without separate owner authorization.
- Never run destructive Git commands (reset, clean, stash, forced checkout/rebase/merge, force-push). Preserve unrelated working-tree files and user changes.

## Resume protocol

1. Fetch PR #8 and read its current head SHA. Never assume the baseline SHA above is still the current head.
2. Read this checkpoint and compare each status below with the current branch contents and latest commits.
3. Resume at the first item not marked **VERIFIED COMPLETE**.
4. Do not repeat completed work. Do not overwrite a newer commit or proceed if the branch head has changed unexpectedly.
5. For each stage, add regression tests, implement the smallest safe change, run the full quality suite, and update this checkpoint with commit SHA, test results and next action.
6. Keep the PR Draft and unmerged. A green CI run is not permission to merge.

## Initial independent-review findings

### P0 / P1 — Completeness must fail closed on contradictory observations

- A canonical observation on a date classified as exchange-closed is currently ignored by the daily evaluator rather than treated as a contradiction.
- Canonical observations outside an instrument's verified lifetime are currently not a completeness blocker.
- For open trading days, observed continuous bars outside the expected calendar slots are not surfaced as an explicit blocker.
- The current final-status decision can return `NO_DATA` via an `all_expected_no_bar` branch even when unrelated blocking reasons exist. Status classification must not mask blockers.
- Required result: no contradictory, unplaced, out-of-session or out-of-lifetime canonical observations may coexist with a `COMPLETE` result.

### P0 / P1 — Instrument lifecycle identity and temporal boundaries

- Verify that `lifecycle.instrument_key` exactly matches the report's `instrument_key`.
- Missing listing or delisting bounds must not be interpreted as proof of activity for dates that are not covered by verified evidence.
- An `active_state is None` result must remain unassessed and block `COMPLETE`.
- Verified lifecycle provenance must be represented and validated; do not invent listing/delisting dates.
- Data outside verified lifecycle dates must be flagged as contradictory evidence, not silently ignored.

### P1 — Calendar source coverage and schedule-window enforcement

- `calendar_complete=True` must require authoritative sources whose combined coverage actually covers the full claimed calendar interval, not merely the presence of one or more verified sources.
- Calendar schedule windows must be checked for coverage, overlap, gaps and source references.
- `resolve_day()` must actually apply the applicable versioned schedule window for ordinary trading days; it must not ignore `schedule_windows` and always use a hard-coded fallback.
- Keep unknown dates and unsupported schedule semantics fail-closed. Do not declare 2026 or 2027 complete until evidence is actually complete.

### P1 — Completeness CLI must accept and validate lifecycle evidence

- Add a documented `--lifecycle-json` input to `scripts/report_completeness.py`.
- Validate its structure, instrument identity, dates, verification status and provenance.
- Without lifecycle evidence the CLI must continue to report `NOT_ASSESSED`/incomplete, never `COMPLETE`.
- The CLI must not infer lifecycle from today's instrument master.

### P2 — CAS coverage and report correctness

- Completeness must account for expected and observed closing-auction bars separately from continuous-session bars when historical CAS eligibility is verified.
- For unverified historical CAS eligibility, keep the relevant window `NOT_ASSESSED`; do not assume CAS or non-CAS.
- If CSV output is requested without JSON output, the CLI must still write the CSV.
- Ensure JSON/CSV schemas, counts and reason codes have precise names and meanings. A raw-artifact SHA must not be mislabeled as a manifest hash.

## Implementation plan

| Stage | Scope | Status |
|---|---|---|
| 0 | Reconfirm current PR head, branch and CI; preserve Draft/unmerged state | VERIFIED COMPLETE at baseline |
| 1 | Add adversarial regression fixtures for contradictory/closed/out-of-lifetime/unexpected bars and status precedence | TESTS COMMITTED — expected to fail until implementation lands |
| 2 | Fix lifecycle identity, evidence coverage and temporal unknowns | NOT STARTED |
| 3 | Fix completeness classification, observation accounting and status precedence | NOT STARTED |
| 4 | Fix calendar source coverage, schedule-window validation and actual schedule resolution | REGRESSION TESTS ADDED — implementation pending |
| 5 | Add lifecycle JSON CLI support; fix standalone CSV output and report metadata names | NOT STARTED |
| 6 | Add CAS expected/observed/missing slot coverage and tests | NOT STARTED |
| 7 | Run full local checks, build isolated wheel, run exact-head GitHub CI | NOT STARTED |
| 8 | Independent review of final diff and checkpoint update | NOT STARTED |

## Required test scenarios

At minimum, add tests proving:

1. Candles on an exchange-closed date cause a blocking contradiction and cannot produce `COMPLETE`.
2. Candles before listing or after delisting cause a blocking contradiction.
3. An unverified or identity-mismatched lifecycle cannot produce `COMPLETE`.
4. Missing listing or delisting evidence yields `NOT_ASSESSED` for the uncovered side of the requested range.
5. Extra canonical bars outside the expected session grid are reported and block `COMPLETE`.
6. An all-no-data result does not mask lifecycle, calendar, acquisition or other blockers.
7. Calendar-complete construction fails when source coverage has holes in the claimed range.
8. Schedule-window gaps and overlaps fail validation.
9. A changed versioned schedule window changes expected slots through `resolve_day()`.
10. A schedule rule must be supported by an appropriate source reference.
11. Lifecycle JSON CLI accepts valid, matching evidence and rejects malformed, unverified or mismatched evidence.
12. CSV-only output creates a CSV file.
13. CAS-eligible sessions account for expected/observed/missing CAS slots; unknown historical CAS eligibility is `NOT_ASSESSED`.
14. Full existing regression suite remains green.

## Verification policy

Run and report the actual results for:

- `uv run --no-sync ruff format --check src tests scripts`
- `uv run --no-sync ruff check src tests scripts`
- `uv run --no-sync mypy src tests scripts`
- `uv run --no-sync pytest -v`
- Wheel build and isolated Python 3.11 offline installation/import check.
- GitHub Actions CI for the exact final PR head SHA.

Never report an unrun test as passed. Never weaken or delete a test to achieve a green suite.

## Latest progress

- Current PR head: `f05f4c5f763e0e64219d7c978798ffe25cce09cd` on `fix/e2e-audit-hardening`.
- PR #8 remains open, Draft and unmerged. Do not merge or mark ready without separate owner authorization.
- Implemented and committed:
  - Lifecycle identity/provenance validation and three-state date-boundary handling.
  - Completeness contradiction accounting for closed dates, lifecycle boundaries, unexpected session-grid bars and blocker-aware `NO_DATA` classification.
  - Versioned calendar schedule-window validation and actual `resolve_day()` schedule-window use.
  - Lifecycle JSON CLI input and CSV-only output path.
  - Separate continuous/CAS completeness counts; unknown historical CAS eligibility remains unassessed.
  - Completeness report schema version 1.1 and accurately named raw artifact hash field.
  - Regression tests for verified CAS and unknown CAS eligibility.
- Exact-head CI run `53253242512` on `2d382f5cd008ab415cefe34750c46044b0fb01b9`:
  - Ruff lint: PASS.
  - Ruff format: PASS.
  - MyPy: PASS.
  - Pytest: FAIL — 289 passed, 8 failed.
- Pytest failure groups from run `53253242512`:
  1. `calendar.py` had uninitialized local `cas_start`/ `cas_end` in the schedule-window resolver. A fail-safe initialization fix was committed as `f05f4c5f763e0e64219d7c978798ffe25cce09cd`.
  2. Four completeness/status expectations currently return `NOT_ASSESSED` where tests require `INCOMPLETE`; investigate status precedence and ensure confirmed contradictions dominate unassessed calendar/lifecycle evidence.
  3. The lifecycle identity/boundary test has a missing blocker assertion; inspect the exact fixture and report's lifecycle-key/unknown-boundary path.
  4. The CSV-only CLI test receives non-JSON stdout; inspect CLI stderr/exit and fix the underlying failure, not the test.
- A new CI run `53254213351` is in progress for current head `f05f4c5f763e0e64219d7c978798ffe25cce09cd`. It has not yet been verified.
- Do not claim the remediation is complete. No all-green exact-head CI has been obtained for the current remediation.
- Follow-up after reconnect (2027-01-02):
  - Confirmed PR #8 is still open, Draft and unmerged.
  - Confirmed current branch head before this follow-up was `f05f4c5f763e0e64219d7c978798ffe25cce09cd`.
  - Inspected CI run `53254213351`: Ruff lint and format passed; MyPy failed because `cas_start` / `cas_end` were re-annotated in the schedule-window branch (`no-redef`); pytest and wheel checks were skipped.
  - Corrected the duplicate annotations by assigning `None` without re-annotating in `calendar.py`.
  - Fix commit: `708820fe8582bd1f240c299ca3c4e2cd400b132c`.
  - Additional targeted fix: lifecycle instrument-key mismatch is now reported before lifecycle provenance validation, so an identity mismatch cannot be hidden by missing provenance fields.
  - Fix commit: `5d82dc745b154317fd3c1d28c962a7d86bcdbcff`.
  - Exact-head CI for commits `708820f` and `5d82dc7` has not yet been observed; do not claim validation.
- Next action: obtain exact-head CI for current branch head `5d82dc745b154317fd3c1d28c962a7d86bcdbcff`; inspect remaining lifecycle/status/CLI failures and resolve them with regression tests. Keep the PR Draft and unmerged.
