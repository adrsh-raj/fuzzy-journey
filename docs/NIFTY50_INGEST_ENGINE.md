# NIFTY 50 Historical Dataset & Daily Incremental Ingestion Engine

Scope: Point-in-time **NIFTY 50 equity constituents** (every stock active in NIFTY 50 from `2022-01-01` onward) plus **`NSE_INDEX|Nifty 50`** at **5-minute (`minutes/5`)** resolution. No strategies, signals, backtesting, ML, or broker orders.

## Authoritative Public Files

- Point-in-time membership registry: `configs/universes/nifty50_membership_2022_2027.json` (64 unique securities, 65 non-overlapping intervals, 4 evidenced temporary demerger 51-constituent windows: `JIOFIN` 2023, `ITCHOTELS` 2025, `TMCV` 2025, `KWIL` 2025–2026; 3 NSE CML rename/symbol-change transitions: `ZOMATO->ETERNAL`, `TATAMOTORS->TMPV`, `LTIM->LTM`).
- Archived primary-source NSE Indices press releases & NSE CML circulars: `docs/evidence/nifty50/`.
- Revised calendar snapshots: `configs/calendars/nse_eq_calendar_2023_v2_partial.json` (`NSE/CMTR/57285`: `2023-06-28` trading, `2023-06-29` Bakri Id holiday) and `configs/calendars/nse_eq_calendar_2024_v2_partial.json` (`NSE/CMTR/60338`, `NSE/MSD/60340`, `NSE/MSD/60677`, `NSE/MSD/61893`, `NSE/CMTR/64960`).
- Legacy starter 10-symbol watchlist `configs/instruments.yaml` and all legacy SQLite DBs/snapshots remain preserved untouched.

## New Versioned Private Data Paths (gitignored)

- Canonical DB v1 (immutable historical archive): `<data_dir>/canonical/nifty50_canonical_v1.sqlite3`
- Canonical DB v2 (active; 24 DR split-session index bars reclassified + 5 quarantine provenance paths linked): `<data_dir>/canonical/nifty50_canonical_v2.sqlite3`
- Historical backfill journal: `<data_dir>/canonical/nifty50_backfill_state.sqlite3`
- Daily incremental state journal: `<data_dir>/canonical/nifty50_daily_state.sqlite3`
- Daily run manifests + `.sha256` sidecars: `<data_dir>/manifests/daily_runs/`

## CLI Usage

```bash
# Historical backfill dry-run plan (zero network, zero writes)
uv run --no-sync python scripts/nifty50_backfill.py --from-date 2022-01-01 --to-date 2027-01-01 --dry-run

# Daily incremental 5-minute engine
uv run --no-sync python scripts/daily_ingest.py --universe nifty50 --interval 5m --dry-run
uv run --no-sync python scripts/daily_ingest.py --universe nifty50 --interval 5m --status
uv run --no-sync python scripts/daily_ingest.py --universe nifty50 --interval 5m --as-of-date 2027-01-01 --dry-run
uv run --no-sync python scripts/daily_ingest.py --universe nifty50 --interval 5m
```

## Local `systemd --user` Schedule (`16:15 Asia/Kolkata` Mon–Fri)

```bash
# Install disabled (default safe mode):
bash deploy/systemd/install_user_timer.sh

# Install and enable only after dry-run, tests, status check, and live smoke test pass:
bash deploy/systemd/install_user_timer.sh --enable

# Status / uninstall:
systemctl --user status fuzzy-journey-nifty50-daily.timer
journalctl --user -u fuzzy-journey-nifty50-daily.service -n 50
systemctl --user disable --now fuzzy-journey-nifty50-daily.timer
```

## Honest Data-Truth Caveats

1. **Delisted `HDFC` (`DELISTED:NSE:HDFC`)**: Suspended `2023-07-13` (`NSE/CML/57423`), absent from `NSE_2027-01-02.json.gz`, and Upstox V3 returns HTTP 400 `UDAPI100011` for `NSE_EQ|INE001A01036`. Preserved honestly as `UNAVAILABLE_PROVIDER_DELISTED`; never merged into `HDFCBANK`.
2. **Baseline `2022-01-01..2022-03-30`**: Reconstructed by exact backward roll from `ind_nifty50list.csv` (`2027-01-02`) across scanned 2021-12..2026-12 NSE Indices press releases (no contemporaneous `2022-01-01` CSV archived, marked `PARTIAL`).
3. **Index volume & OI**: Upstox emits literal `0` placeholders on `NSE_INDEX|Nifty 50`; raw bytes remain verbatim while canonical schema `2.0` normalizes them to `NULL` with `volume_availability = "PROVIDER_ZERO_PLACEHOLDER_NOT_APPLICABLE"`.
4. **Historical CAS eligibility & calendars**: Annual 2022–2027 calendar snapshots remain `partial` until full-year circular sweeps finish; current BOD `cas_eligible` is never promoted into historical per-date eligibility.
