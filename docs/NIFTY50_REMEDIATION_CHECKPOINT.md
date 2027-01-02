# NIFTY 50 Remediation Checkpoint

Updated: `2027-01-02` (`Asia/Kolkata`)  
Worktree: `/home/kali/Videos/fuzzy-journey-nifty50`  
Branch: `feat/nifty50-ingest-engine`  
Starting HEAD: `b6a21acb8a050d1eaa8e7e94896546ead7f38f53`  
Active background tasks: `0` (before commit/push/CI dispatch)

## Preserved Repository & DB State

- **PR #8:** `OPEN`, `isDraft: true`, `mergedAt: null`, `base=main`, `head=fix/e2e-audit-hardening` (`b2fbade745623c2cc021bf1a8bb5d3c300fc0c21`). Untouched.
- **PR #9:** `OPEN`, `isDraft: true`, `mergedAt: null`, `base=fix/e2e-audit-hardening`, `head=feat/nifty50-ingest-engine`. Unmerged.
- **Issue #7:** `OPEN`. Untouched.
- **Canonical DB `v1` (immutable):** `data/canonical/nifty50_canonical_v1.sqlite3`, `4.8G`, SHA-256 `ead1413944775be4c5cf5805e42a711c8f6678cf96868d2f06f712689cd92b4c`.
- **Canonical DB `v2` (active):** `data/canonical/nifty50_canonical_v2.sqlite3`, `4.8G`, SHA-256 `d75d57e44f315ac461bf3786d9dcba61bf938e1b5f2719d1c1f4a9ce728383ff`, `PRAGMA quick_check: ok`.
- **Disk free:** `9.7G` on `/home/kali/Videos/fuzzy-journey`.
- **Daily timer:** `fuzzy-journey-nifty50-daily.timer` **`enabled`**, updated to **`OnCalendar=*-*-* 16:15:00 Asia/Kolkata`** (`Persistent=true`), targeting `nifty50_canonical_v2.sqlite3`, next run `Sun 2027-01-03 16:15 IST` (no-op on closed Sunday; covers future official weekend special sessions).

## Completed Batches

- **Batch A (Calendar evidence):** Downloaded, visually inspected, archived under `docs/evidence/calendars/`, SHA-256 verified, and structurally linked `CMTR61302.pdf`, `CMTR74466.zip`, and `CMTR77754.pdf` into `nse_eq_calendar_2024_v2_partial.json` and `nse_eq_calendar_2026_v2.json`. All annual calendars remain `calendar_complete=false`; `2027-10-29` remains `pending_session`.
- **Batch B (Live probes & registers):**
  - Upstox V3/V2 probe confirmed `HDFC Ltd` (`INE001A01036`) returns `HTTP 400 UDAPI100011` on V3 `minutes/5`, V2 `1minute`, and V2 `day`.
  - Upstox V3 probe confirmed `2022-03-07 09:30:00` is genuinely omitted upstream (`RELIANCE`, `INFY` return `74` bars).
  - Upstox V3 probe confirmed `HDFCBANK 2024-06-25 09:15:00` still serves corrupt OHLC `[835.6, 843.8, 837.4, 843.8]`.
  - Upstox V3 probe confirmed `RELIANCE 2026-12-30 15:40:00` is the CAS 2.0 equilibrium-match print (`flat 1220.7, vol=1,577,899`; `15:30` & `15:35` are flat zero-volume).
  - Generated `docs/NIFTY50_DATA_GAP_REGISTER.csv` (`490` rows, `28,399` missing slots) and `docs/NIFTY50_EXTRA_QUARANTINE_REGISTER.csv` (`234` rows: `229` extra + `5` quarantined).
  - Ran `audit_nifty50_completeness.py` twice on `v2` — byte-identical JSON (`a6a8572b53525768a403b5dc262d90e79924901454c6fa136120c1d06b4f7379`) and per-date CSV (`e2965162f971419c76a5aa83eb2be362b291f4a4347563cb25cf46eb0f91da79`).
- **Batch C (Universe):** Verified `29/29` archived primary PDFs/CSV in `docs/evidence/nifty50/` match SHA-256 (`0` missing, `0` mismatch); `64` unique securities, `65` periods, `1,629` days = `50`, `199` days = `51` (4 evidenced spin-off windows).
- **Batch D (Scheduler):** Updated `fuzzy-journey-nifty50-daily.timer` to daily (`*-*-* 16:15:00 Asia/Kolkata`, `Persistent=true`) and updated `_session_completion_time_ist` in `daily.py` to account for `closing_auction_slots_ist`. Added regression tests in `tests/unit/test_calendar_evidence_links.py`.

## Authoritative Phase 4 Scope (Discovered, NOT Started)

Defined in `ARCHITECTURE.md` lines 169–176: **Phase 4 — Signal engine and explanations** (rule-based `BUY SETUP`, `SELL SETUP` informational-only, `WAIT`, `NO TRADE`, no ML initially, complete-bar-only, `forming`/`confirmed`/`invalidated`/`expired` states, deterministic replay & no-lookahead gate).

## Exact Next Action

1. Owner reviews `docs/NIFTY50_DATA_TRUTH_GATE_REPORT.md` and decides how to resolve `HDFC Ltd` (`INE001A01036`, `28,287` slots) and remaining `G4` gaps (commercial intraday data procurement vs explicit documented exception).
2. After `Mon 2027-01-04 16:15 IST`, verify timer Run 1 fresh insertion into `nifty50_canonical_v2.sqlite3`, then execute:
   ```bash
   uv run --no-sync python scripts/daily_ingest.py --universe nifty50 --interval 5m --as-of-date 2027-01-04 --data-dir /home/kali/Videos/fuzzy-journey/data
   ```
   to confirm `0` duplicates/revisions and `51/51` idempotent skips (**G9**).
