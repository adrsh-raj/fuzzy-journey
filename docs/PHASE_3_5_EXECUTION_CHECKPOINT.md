# Phase 3.5 Execution Checkpoint

**Single Resume Authority** for the authorized Phase 3.5 Data Truth Gate milestone ([Issue #7](https://github.com/adrsh-raj/fuzzy-journey/issues/7), [PR #8](https://github.com/adrsh-raj/fuzzy-journey/pull/8)).

- **Last Updated (UTC):** `2027-01-02T06:27:00Z`
- **Repository:** `https://github.com/adrsh-raj/fuzzy-journey`
- **Authorized Branch:** `fix/e2e-audit-hardening` (PR #8 base `main` at `d82563ad8bb485acc1bf10f785d8b7edced1af0d`)
- **Active Working Tree:** Detached worktree `/home/kali/Videos/fuzzy-journey-pr8-work` based on `7b9b5503c071622ba8a4c80e3998672d8b4d4828`. Original `/home/kali/Videos/fuzzy-journey` remains untouched at `2caa263408deb02378aef5be240c1496b7b38e7e` (`.agents/`, `AGENTS.md`, `.env`, `data/` preserved).
- **PR #8 State:** Open, **Draft**, **unmerged**. Issue #7 remains **open**.
- **Verdict (Partial-Close Rule):**
  - **`ENGINEERING_IMPLEMENTATION: PASS`**
  - **`DATA_TRUTH_GATE: BLOCKED`**
  - **`ENGINEERING COMPLETE / DATA GATE BLOCKED`**
- **Latest Verified Local Quality Gate (before commit):**
  - `uv run --no-sync ruff format --check src tests scripts` → `72 files already formatted` (exit `0`)
  - `uv run --no-sync ruff check src tests scripts` → `All checks passed!` (exit `0`)
  - `uv run --no-sync mypy src tests scripts` → `Success: no issues found in 72 source files` (exit `0`)
  - `uv run --no-sync pytest -q` → `306 passed in 2.44s` (exit `0`)
  - `uv build --out-dir /tmp/fuzzy-journey-phase-3-5-dist-v2` → sdist + wheel built (exit `0`)
  - Isolated Python 3.11 `--offline` wheel import → `ISOLATED_WHEEL_OK modules=45 py.typed=True` (exit `0`; `45` submodules under `fuzzy_journey`)

## Work Package Status Matrix

| WP | Scope | Status | Notes |
|---|---|---|---|
| A | F5 Replay identity, provenance & revisions | PASS | `canonical_observations` tracks `delivery_classification`/`from_date`/`to_date`; append-only `observation_revisions` + triggers; `NON_EXCHANGE_SOURCE_OFFSET` excluded from `replay_equivalence_map()`. Live `--refetch-completed` (`RELIANCE`/`INFY` `2026-12`) returned `IDENTICAL_DELIVERY`. 2-day cross-delivery replay raised `1,176` `cas_eligible_status` metadata-only diffs (`0` OHLCV diffs). |
| B | F6 Retrieval watermark end-to-end | PASS | Strict timezone-aware UTC watermark checks across `normalizer.py`, `upstox.py`, `pipeline.py`. |
| G | F12 Canonical manifest digest, BOD cross-check & trust model | PASS | `compute_manifest_semantic_digest()`, BOD `(key, symbol, ISIN)` & SHA cross-checks, `TAMPER_EVIDENT_ONLY` / `UNSIGNED_LEGACY` labels, ADR 0002 updated. |
| F | F10 Versioned NSE calendars (2022–2027) & CAS 2.0 | BLOCKED (external coverage) | Primary `CMTR77355.zip` + CAS 2.0 FAQ + `73362`/`74466.zip`/`76170`/`76963.zip` + 2022–2025 holiday/Muhurat/Budget/election PDFs archived & hashed. Snapshots `2022..2025_v1_partial` + `2026_v2` added. All stay `calendar_complete: false`. |
| H | Point-in-time instrument lifecycle & universe | BLOCKED (source provenance) | Code fail-closed; fixed 10-symbol engineering sample (not survivorship-free); official archived NSE/issuer listing PDFs pending. |
| C | F7 Corporate actions empirical verification & price basis | BLOCKED (official docs & full register) | Upstox V3 docs silent; `/v2/fundamentals/{isin}/corporate-actions` returned `2026`-only events. Live 5m windows show empirical back-adjustment for `KOTAKBANK` `5:1` split (`2026-01-14`), `RELIANCE` `1:1` bonus (`2024-10-28`), `HDFCBANK` `1:1` bonus (`2025-08-26`); dividends/demergers/mergers/revision timing remain unconfirmed → `UNCONFIRMED`. |
| I | Tick-size unit verification | BLOCKED (`unconfirmed`) | `2026-12` price increments across all 10 symbols match paise (`5.0→0.05`, `10.0→0.10`), corroborating `CMTR/62174` & `CMTR/76441`, but Upstox docs omit units → stays `"unconfirmed"`. |
| D | F8 Overnight vs intraday risk | PASS | Added `and not opening_gap` guard (`v1.5`). Verified E2E on `84,563` real `RELIANCE` pre-CAS bars. |
| E | F9 Same-slot relative volume | PASS | `session_class:slot_regime:HH:MM` slot isolation + sample count & diagnostics (`v1.5`). Verified `2024-11-01` Muhurat isolation (`n=0`). |
| J | Bounded backfill (2022-01-01..2027-01-01) & snapshot | PASS (acquisition & snapshot; gate `BLOCKED`) | Fixed `Content-Encoding: gzip` double-decode bug, deferred row-level OHLC inequalities to Phase 1/2 quarantine (`3` corrupt `2024-06-25T09:15` opening bars caught on `HDFCBANK`, `ICICIBANK`, `BHARTIARTL`), and fixed `snapshot.py` `unassessed_date_ranges` serialization (`list(rep.unassessed_date_ranges)`). `610/610` chunks `SUCCEEDED`, `926,161` raw rows, `921,268` canonical rows, `6,109` quarantine rows, `1,176` metadata revisions (`1.1G` under gitignored `data/`, `23G` free). Snapshot `v2` `snap_769348d21b933c51` (`digest=769348d21b933c519fd22e0724b01e32d80e5e5bd79472a3b9d0b4709aa79e52`, `BLOCKED`). |
| K | E2E QA, docs, commit/push & exact-head CI | IN_PROGRESS | Docs & closeout report written; next: commit, push, update Draft PR #8, verify exact-head CI. |

## Do-Not-Repeat List

- Do **not** re-run the `610`-chunk `2022-01-01..2027-01-01` backfill (all `610/610` `SUCCEEDED` in `data/canonical/backfill_state.sqlite3`).
- Do **not** commit or upload `data/` or `.env`.
- Do **not** merge PR #8 or close Issue #7.

## Exact Next Action

1. Review `git status --short`, commit scoped changes cleanly in `/home/kali/Videos/fuzzy-journey-pr8-work`, push `git push origin HEAD:refs/heads/fix/e2e-audit-hardening`.
2. Update Draft PR #8 description via `gh api --method PATCH` (keep Draft & unmerged).
3. Watch exact-head GitHub Actions CI run until completion and record exact SHA + run URL in `docs/PHASE_3_5_CLOSEOUT.md` (or final report).
4. Close Data Truth Gate only after resolving the 6 blockers listed in `docs/PHASE_3_5_CLOSEOUT.md` Section 7.
