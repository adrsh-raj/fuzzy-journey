# NIFTY 50 Data-Truth Gate Report (`G0`–`G10`)

Date: `2027-01-02` (`Asia/Kolkata`)  
Branch: `feat/nifty50-ingest-engine`  
**Overall Remediation Outcome:** **`REMEDIATION BLOCKED`**  
**Phase 4 Status:** **`PHASE 4 NOT STARTED`** (strict gate sequencing; authoritative Phase 4 definition located at `ARCHITECTURE.md` §Phase 4 — Signal engine and explanations).

## Gate Matrix

| Gate | Status | Evidence / Exact Basis |
| --- | --- | --- |
| **G0 — Safe baseline** | **`PASS`** | Verified clean worktree `/home/kali/Videos/fuzzy-journey-nifty50` on `feat/nifty50-ingest-engine` (`b6a21ac`), all 4 worktrees preserved, PR #8 (`b2fbade`) & PR #9 Draft/OPEN/unmerged, Issue #7 OPEN, `v1` DB SHA-256 unchanged, zero secrets exposed. |
| **G1 — Calendar evidence** | **`PASS`** | `CMTR61302.pdf`, `CMTR74466.zip` (inner `CMTR74466.pdf` + FAQ inspected), and `CMTR77754.pdf` downloaded directly from `nsearchives.nseindia.com`, archived in `docs/evidence/calendars/`, SHA-256 verified, linked in `sources[]`, `day_rules` (`2024-03-26..28`), and `schedule_windows.source_refs` (`Aug 3..Dec 6`, `Dec 7..Dec 31`). |
| **G2 — Calendar semantics** | **`PASS`** (code & fail-closed behavior) | `test_calendar_evidence_links.py` & `test_audit_intraday_completeness.py` verify boundaries (`2026-12-04` vs `2026-12-07`), `calendar_complete=false` across all 6 years, `2027-10-29` `pending_session`, `NOT_ASSESSED` historical CAS without date-specific evidence, zero weekday fallback on `UNKNOWN` dates. *(Note: `1,638` dates remain `PARTIAL` pending full-year circular sweeps; does NOT certify full calendar completeness.)* |
| **G3 — Historical universe** | **`PASS`** (evidenced structure; baseline `PARTIAL` noted) | `64` unique securities / `65` non-overlapping periods; `29/29` archived NSE Indices & CML PDFs match SHA-256; `1,629` days = `50`, `199` days = `51` (4 evidenced demerger spin-offs); `HDFC` separate from `HDFCBANK`; `NSE_INDEX|Nifty 50` distinct. Baseline `2022-01-01..2022-03-30` remains marked `PARTIAL` (backward-rolled; no archived `2022-01-01` CSV). |
| **G4 — Missing data** | **`FAIL`** | `28,399` missing slots registered in `docs/NIFTY50_DATA_GAP_REGISTER.csv` (`490` rows, zero residual): **(1) `28,287` `HDFC Ltd` slots** (`378` trading days) unavailable across Upstox V3 `minutes/5` and V2 `1minute`/`day` (`HTTP 400 UDAPI100011`), no free lawful 5m source exists; **(2) `49` `2022-03-07 09:30:00` equity slots** confirmed omitted live by Upstox V3 (`RELIANCE`, `INFY` return `74` bars); **(3) `58` SPOS/listing-open slots** pending primary per-event NSE PDF archival before denominator adjustment; **(4) `5` quarantined `2024-06-25 09:15:00` slots** confirmed corrupt live by Upstox V3. Zero synthetic candles created. |
| **G5 — Extra / quarantine** | **`PASS`** (dispositioned; 5 quarantined remain excluded) | Every single extra (`179` index + `50` equity `2026-12-30 15:40:00` CAS 2.0 equilibrium match) and quarantined (`5` `2024-06-25 09:15:00`) row is accounted for with SHA-256 & provenance in `docs/NIFTY50_EXTRA_QUARANTINE_REGISTER.csv` (`234` rows). Nothing silently deleted or unverifiedly promoted. |
| **G6 — Audit reproducibility** | **`PASS`** | Two consecutive `audit_nifty50_completeness.py` runs on `v2` produced byte-identical SHA-256 digests: JSON `a6a8572b53525768a403b5dc262d90e79924901454c6fa136120c1d06b4f7379`, per-date CSV `e2965162f971419c76a5aa83eb2be362b291f4a4347563cb25cf46eb0f91da79`. |
| **G7 — Database integrity** | **`PASS`** | `v1` immutable (`ead1413944775be4c5cf5805e42a711c8f6678cf96868d2f06f712689cd92b4c`), `v2` migrated reproducibly (`d75d57e44f315ac461bf3786d9dcba61bf938e1b5f2719d1c1f4a9ce728383ff`, `PRAGMA quick_check: ok`), `24` DR split rows reclassified to `continuous`, `5/5` quarantine provenance paths linked. No further DB mutation required in this batch. |
| **G8 — Daily engine** | **`PASS`** | `fuzzy-journey-nifty50-daily.timer` updated from `Mon..Fri` to daily `OnCalendar=*-*-* 16:15:00 Asia/Kolkata` (`Persistent=true`, `enabled`, next run `Sun 2027-01-03 16:15 IST` no-op; covers official weekend special sessions). `_session_completion_time_ist` updated to include `closing_auction_slots_ist`. Deterministic tests cover fresh insert, partial failure & retry, catch-up, holiday no-op, and lock/redaction. |
| **G9 — Live fresh-session ingestion** | **`PENDING`** (`FAIL` until run) | Prior `2027-01-01` runs tested duplicate delivery (`3,927/3,927`) and idempotent skip (`51/51`). Today is Saturday `2027-01-02`; next completed NSE session is **Monday `2027-01-04`**. Fresh-insert + repeat-run idempotency test cannot run until Monday's close. |
| **G10 — CI / package** | *Pending final push & dispatch* | Will be verified against exact final commit SHA on `feat/nifty50-ingest-engine` and recorded in PR #9 comment and final handoff. |

## Why Phase 4 Is NOT Started

Per §7 strict sequencing:
1. **G4 is `FAIL`**, primarily due to **`28,287` missing `HDFC Ltd` (`INE001A01036`) 5m slots** (unavailable across Upstox V3/V2; no free lawful source identified), plus `49` `2022-03-07 09:30` vendor omissions, `5` `2024-06-25 09:15` corrupt OHLC rows, and `58` SPOS/listing-open slots pending primary PDF archival.
2. **G9 is `PENDING`** until Monday `2027-01-04` closes and executes live fresh insertion + repeat-run idempotency.
3. Additional external `DATA_TRUTH` items remain open: `1,638` `PARTIAL` calendar dates, backward-rolled `2022-01-01..2022-03-30` membership baseline, historical per-date CAS eligibility archive, Upstox V3 corporate-action adjustment policy & history, and Upstox BOD `tick_size` units.

## Action Needed to Unblock Phase 4

1. **Owner decision on `HDFC Ltd` (`2022-01-01..2023-07-12`)**: either authorize licensing a commercial historical intraday vendor covering delisted NSE cash equities (e.g., NSE Data & Analytics, Global Datafeeds, or TrueData — verify licensing, price, timestamp convention, raw vs adjusted basis, and ISIN identity before procurement), **or** record an explicit signed exception waiving `HDFC Ltd` intraday coverage in the research universe.
2. **Execute G9** after `Mon 2027-01-04` market close (`16:15 IST` timer run + repeat-run idempotency check).
3. **Optional tightening**: archive primary NSE SPOS/listing circulars for the 8 demerger dates (`58` slots), decide policy for the `5` quarantined `2024-06-25 09:15` bars & `49` `2022-03-07 09:30` vendor omissions, and complete full-year circular sweeps if moving annual calendars to `calendar_complete=true`.
