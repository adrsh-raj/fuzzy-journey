# NIFTY 50 Calendar Evidence Audit (Structured Primary Sources)

Date: `2027-01-02` (`Asia/Kolkata`)  
Branch: `feat/nifty50-ingest-engine`  
Scope: NSE Capital Market / `NSE_INDEX|Nifty 50`, `2022-01-01..2027-12-31` active calendar snapshots.

## 1. Three Newly Archived & Structurally Linked Circulars

| Circular Ref | Official URL | Published | Effective / Covered Dates | Local Archive Path | Bytes | SHA-256 | Retrieved (UTC) | Structured Calendar Linkage |
| --- | --- | --- | --- | --- | ---: | --- | --- | --- |
| `NSE/CMTR/61302` (`43/2024`) | <https://nsearchives.nseindia.com/content/circulars/CMTR61302.pdf> | `2024-03-22` | `2024-03-26..2024-03-28` | `docs/evidence/calendars/CMTR61302.pdf` | `184,099` | `cf567916ff09978c84a13499fd3c8d554fcbe1b13dc825e1a13b00ddb735721d` | `2027-01-02T15:10:22.224729+00:00` | `nse_eq_calendar_2024_v2_partial.json`: `sources[nse_cmtr_61302]` + 3 `regular_trading_day` `day_rules` (`2024-03-26`, `27`, `28`, `09:15..15:25`, `expected_schedule_id="nse_eq_pre_cas_v2"`, `is_verified=true`; zero altered hours). |
| `NSE/CMTR/74466` (`71/2026`) | <https://nsearchives.nseindia.com/content/circulars/CMTR74466.zip> | `2026-05-29` | `2026-08-03..2026-12-06` | `docs/evidence/calendars/CMTR74466.zip` | `386,864` | `11bbe31123cfcb3e8fbd269cc0e2a9f2eed39ca198cb1ff6d41d6bf76b3e4b9d` | `2027-01-02T15:11:12.950163+00:00` | `nse_eq_calendar_2026_v2.json`: `sources[nse_cmtr_74466]` + `schedule_windows[nse_eq_cas_2026_08_03_to_2026_12_06_v2].source_refs` (`["nse_cmtr_73362", "nse_cmtr_74466"]`). Inner `CMTR74466.pdf` SHA-256 `50778523b491d582a7b367c7c7d64aabaefe0bc43eefba16b89364295c71fdbe`. |
| `NSE/CMTR/77754` (`165/2026`) | <https://nsearchives.nseindia.com/content/circulars/CMTR77754.pdf> | `2026-12-03` | `2026-12-07..2026-12-31` | `docs/evidence/calendars/CMTR77754.pdf` | `260,386` | `16b68026f1561bcbab2fe69beb0a73a7f1150c3a1bdc6c438a75e75308b7a440` | `2027-01-02T15:12:03.756335+00:00` | `nse_eq_calendar_2026_v2.json`: `sources[nse_cmtr_77754]` + `schedule_windows[nse_eq_cas_from_2026_12_07_v2].source_refs` (`["nse_cmtr_77355", "nse_cmtr_77754"]`). |

### Visual Inspection Findings

- **`CMTR61302.pdf` (6 pages):** Table on page 1 confirms `March 26, 2024 to March 28, 2024` = **Live Trading**, **Disaster Recovery (DR)**, **"As per normal market timings"**. `March 23, 2024` was mock only; `April 01, 2024` returned to Primary site.
- **`CMTR74466.zip` (`CMTR74466.pdf` 6 pages + `Annexure A.xlsx` `da1dad10...` + `Annexure B FAQ v1.0` `06648b68...`):** Confirms initial CAS 20-minute session `15:15–15:35 IST` effective **`August 03, 2026`** (`15:15–15:20` transition/ref, `15:20–15:25` limit+market, `15:25–15:30` limit random close, `15:30–15:35` matching, `15:50–16:00` post-close). Applies to derivative-eligible cash stocks (except SPOS-unresolved scheme ex-date or full-day index halt).
- **`CMTR77754.pdf` (6 pages):** Confirms revised CAS 2.0 (`NSE/CMTR/77355`, `2026-11-06` and `NSE/CMTR/76963`, `2026-10-16`) effective **LIVE from `December 07, 2026`** (normal close `15:30`, transition `15:30–15:31`, CAS `15:31–15:40`, post-close `15:50–16:00 IST`). *(Note: page 5 Annexure 1 contains a minor NSE boilerplate date typo `"November 30, 2026"`; page 1 go-live header and schedule table explicitly state `December 07, 2026`.)*

## 2. Active Calendar Snapshot Status (All Remain `calendar_complete=false`)

| Year | Active File | `calendar_complete` | Notes |
| --- | --- | --- | --- |
| 2022 | `configs/calendars/nse_eq_calendar_2022_v1_partial.json` | `false` | Annual circular `CMTR/50560` + Muhurat `CMTR/54023`; regular window `is_verified=false`. |
| 2023 | `configs/calendars/nse_eq_calendar_2023_v2_partial.json` | `false` | `CMTR/57285` Bakri Id shift (`06-28` open, `06-29` closed); regular window `is_verified=false`. |
| 2024 | `configs/calendars/nse_eq_calendar_2024_v2_partial.json` | `false` | Includes `CMTR/60338`, `MSD/60340`, `MSD/60677`, **`CMTR/61302`**, `CMTR/61518`, `MSD/61893`, `CMTR/64628`, `CMTR/64960`; regular window `is_verified=false`. |
| 2025 | `configs/calendars/nse_eq_calendar_2025_v1_partial.json` | `false` | Annual `CMTR/65587`, Budget `CMTR/65729`, Muhurat `CMTR/70319`; regular window `is_verified=false`. |
| 2026 | `configs/calendars/nse_eq_calendar_2026_v2.json` | `false` | Includes **`CMTR/74466`** (`Aug 3..Dec 6`) and **`CMTR/77754`** (`Dec 7..Dec 31`); `Jan 1..Aug 2` window `is_verified=false`. |
| 2027 | `configs/calendars/nse_eq_calendar_2027_v1_partial.json` | `false` | `CMTR/78111`; `2027-10-29` Muhurat remains `pending_session` (`is_verified=false`). |

## 3. Automated Coverage & Enforcement

Verified by `tests/unit/test_calendar_evidence_links.py`:
- Every `source_refs` in every active snapshot resolves to a valid `sources[]` entry with 64-hex SHA-256 and `https://` URL.
- Live SHA-256 of archived `CMTR61302.pdf`, `CMTR74466.zip`, and `CMTR77754.pdf` matches JSON `sources[].sha256`.
- `2024-03-26..2024-03-28` resolve as `VERIFIED` normal-hours `regular_trading_day` (`09:15..15:25`, 75 slots).
- `2026-12-04` (CAS 1.0 final day) vs `2026-12-07` (CAS 2.0 go-live) use exact distinct CAS windows (`15:15..15:30` vs `15:30..15:35`).
- Historical per-security CAS eligibility remains `NOT_ASSESSED` without date-specific evidence.
- `2027-10-29` remains `pending_session`; dates outside snapshots resolve as `pending_session` (no weekday fallback).
- Intraday audit v2 coverage (`2022-01-01..2027-01-01`, `1,827` days): **`VERIFIED: 189`** (`+3` from `CMTR/61302`), **`PARTIAL: 1,638`**, **`UNKNOWN: 0`**.
