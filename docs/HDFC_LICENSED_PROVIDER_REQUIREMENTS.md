# HDFC Ltd (`DELISTED:NSE:HDFC`) — Licensed Historical 5-Minute Data Requirements

Status: **`REQUIREMENTS PREPARED — PROCUREMENT NOT EXECUTED`** (no paid vendor contacted, no purchase made, no credentials requested).
Strict rule: **NEVER substitute `HDFCBANK` (`INE040A01034`) prices or splice post-merger `HDFCBANK` history into `HDFC Ltd`.**

## 1. Missing Coverage Scope

- **Entity:** Housing Development Finance Corporation Limited (`HDFC`, suspended/delisted following amalgamation into HDFC Bank effective `2023-07-13` per `NSE/CML/57423`, `docs/evidence/nifty50/nse_circulars/CML57423.pdf`).
- **ISIN to corroborate against vendor & exchange master:** `INE001A01036` *(note: `CML57423.pdf` omits ISIN; corroboration against archived NSE bhavcopy/security master or vendor's exchange-sourced historical master is required prior to ingestion).*
- **Missing NIFTY 50 membership window:** `2022-01-01` through `2023-07-12` inclusive (**`378` trading days**, **`28,287` expected 5-minute bar-start slots**: `377` regular sessions × `75` + `2022-10-24` Muhurat × `12`).
- **Existing provider exhaustion evidence (`2027-01-02`):**
  - Upstox BOD master `NSE_2027-01-02.json.gz`: absent.
  - Upstox V3 `GET /v3/historical-candle/NSE_EQ%7CINE001A01036/minutes/5/2023-07-12/2023-07-01`: `HTTP 400 UDAPI100011: Invalid Instrument key`.
  - Upstox V2 `1minute` and `day` endpoints: `HTTP 400 UDAPI100011: Invalid Instrument key`.

## 2. Mandatory Technical & Semantic Compatibility Criteria

Before any candidate dataset is ingested into an additive `nifty50_canonical_v3.sqlite3`:

| Criterion | Required Specification | Rejection Condition |
| --- | --- | --- |
| **Licensing & lawful use** | Explicit written license covering private local storage, research replay, and derived features for a single researcher (no unauthorized redistribution). | Scraped/pirated files, ambiguous terms, or prohibited historical retention. |
| **Security identity** | Point-in-time `HDFC` (`EQ` series, `NSE` Cash Market), independent of `HDFCBANK` (`INE040A01034`). | Any merged/back-linked `HDFCBANK` series. |
| **Interval & timestamp convention** | Native 5-minute OHLCV (`1-minute` aggregated strictly only with explicit documented bar-start rule). Must specify **bar-start vs bar-end** and timezone (`Asia/Kolkata` / UTC). | Unstated bar-start/end semantics or naive timestamps without TZ documentation. |
| **Price adjustment basis** | Explicit declaration of `RAW_UNADJUSTED` vs `SPLIT_BONUS_ADJUSTED` vs `TOTAL_RETURN` across `2022-01-01..2023-07-12`, including exact corporate-action event log (dividends/splits/bonus). | Undocumented adjustment policy. |
| **Volume & currency units** | Share volume (integer, non-negative; zero-volume valid bars preserved, never omitted/imputed) and INR prices. | Contract/value-turnover units substituted for share volume. |
| **Session coverage** | Regular `09:15–15:30 IST` (`75` bars) + `2022-10-24` Muhurat (`18:15–19:15 IST`, `12` bars) + `2023-06-28` open / `2023-06-29` Bakri Id closed (`NSE/CMTR/57285`). | Missing special sessions or imputed holiday bars. |
| **Cross-source boundary validation** | Cross-check ≥ `20` random dates' daily OHLCV sum against official NSE historical CM bhavcopies AND cross-check `2023-07-12` final bar against `HDFC`'s last official trading close. | Unexplained OHLC/volume discrepancies vs official NSE bhavcopy. |
| **Provenance & immutability** | Vendor invoice/terms ref, raw unmodified delivery files + SHA-256 + detached `.sha256` sidecars + manifest JSON; ingested additively into new canonical version (`v3`), never mutating `v1`/`v2`. | Manual CSV edits or in-place patching of `v1`/`v2`. |

## 3. Candidate Lawful Providers to Evaluate (No Commitment / No Purchase)

1. **NSE Data & Analytics (NSEIL Historical Intraday / Tick Data):** Primary authoritative exchange source for CM historical 1-min/tick data covering delisted constituents including `HDFC Ltd` (highest provenance fidelity; evaluate academic/individual researcher pricing and retention terms).
2. **Global Datafeeds (GFDL) / Authorized NSE Data Vendors:** Verify explicit NSE redistribution license, delisted-symbol archive coverage (`2022-01-01..2023-07-12`), bar-start/end convention, and adjustment status.
3. **TrueData Historical Archives:** Same verification checklist as above; explicitly confirm `HDFC Ltd` standalone archive (`INE001A01036`) is un-spliced from `HDFCBANK`.

*Founder approval, written license terms review, and budget sign-off are required before contacting or procuring any commercial provider.*
