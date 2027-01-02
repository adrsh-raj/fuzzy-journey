# Phase 4 — Signal Rule Specification (`v0.1.0-draft`, `DRAFT_UNAPPROVED`)

> **WARNING — UNAPPROVED / DISABLED BY DEFAULT:**
> This document defines the **transparent, rule-based** Phase 4 signal specification, its mandatory fail-closed data-quality firewall, and its append-only SQLite audit store (`fuzzy_journey.signals`). **No predictive thresholds are approved or enabled by default.** `default_draft_rule_config()` sets `approval_status="DRAFT_UNAPPROVED"`, `enabled=False`, and every threshold parameter to `None` — returning **`NO TRADE`** (`RULE_CONFIG_UNAPPROVED_DISABLED`) until a founder-approved configuration is explicitly supplied after Data Truth gates pass.

- **Schema version:** `SIGNAL_SCHEMA_VERSION = "1.1"`
- **Engine version:** `SIGNAL_ENGINE_VERSION = "1.1"`
- **Firewall policy version:** `FIREWALL_POLICY_VERSION = "1.0"`
- **Config-hash version:** `SIGNAL_CONFIG_HASH_VERSION = "1.0"`
- **Signal store schema version:** `SIGNAL_STORE_SCHEMA_VERSION = "1.0"`
- **Mode:** Long-only NSE cash equity (`SELL SETUP` is **informational only** — never shorting, never order placement, zero ML).

---

## 1. Strict 5-Minute Input Contract & Warm-Up

Consumes completed 5-minute `FeatureRecord` snapshots from `fuzzy_journey.features` (`FEATURE_SCHEMA_VERSION = "1.5"`) paired with an explicit `DataQualityContext`. `validate_five_minute_bar_contract()` rejects any violation with `SignalInputError` (and `SignalRecord.__post_init__` plus SQLite `CHECK` constraints enforce the same contract):

- `interval == "5m"` (exact match).
- `bar_end_utc - bar_start_utc == 300s` (5 minutes exact).
- `bar_start_utc` aligned to exact 5-minute UTC boundary (`second == 0`, `microsecond == 0`, `minute % 5 == 0`).
- `available_at_utc == bar_end_utc`.
- `exchange_local_date` and `exchange_local_time` match `bar_start_utc` converted to `Asia/Kolkata`.
- `close_price` must be `None` or a finite positive real (`NaN`, `±inf`, `0`, negatives, `bool`, and non-numeric values raise `SignalInputError`).
- Strictly monotonic `bar_start_utc` per single-instrument engine instance.
- **Required warm-up / burn-in:** `record.burn_in_ready == True` (`series_bar_count >= 250` bars for default `FeatureConfig`).
- **Required upstream indicators (when rule is enabled):** `rsi`, `atr_normalized_ema_spread`, and `relative_volume_same_slot`. `ema_alignment` is required **only** when `require_ema_alignment=True`; `session_vwap_proxy` and `close_price` are required **only** when `require_price_vs_vwap_proxy=True`.
- If any required indicator is `None` (and the firewall passed), the engine outputs **`WAIT`** (`INDICATOR_VALUE_UNAVAILABLE`).

## 2. Mandatory Fail-Closed Data-Quality Firewall

Evaluated **before** every rule check (including on `forming` bars). If any check fails, the engine suppresses directional setups and outputs **`NO TRADE`** with deterministic sorted machine-readable reason codes:

| Failure Class | Reason Code(s) |
| --- | --- |
| Upstream Data Truth Gate not `PASS` | `DQ_DATA_TRUTH_GATE_BLOCKED`, `DQ_DATA_TRUTH_GATE_PARTIAL` |
| Uncompleted / forming or invalid watermark | `DQ_BAR_NOT_COMPLETED_FORMING`, `DQ_WATERMARK_INVALID` |
| Stale market data (`watermark - bar_end > max_data_staleness_seconds`, default `360s`) | `DQ_MARKET_DATA_STALE` |
| Non-continuous session (`closing_auction` / `unclassified_extended`) | `DQ_NON_CONTINUOUS_SESSION` |
| `UNKNOWN` / `PARTIAL` / unvalidated calendar or ambiguous schedule | `DQ_CALENDAR_UNKNOWN`, `DQ_CALENDAR_PARTIAL_NOT_VERIFIED`, `DQ_CALENDAR_NOT_VALIDATED`, `DQ_SESSION_SCHEDULE_AMBIGUOUS` |
| Post-`2026-08-03` CAS eligibility unconfirmed | `DQ_CAS_ELIGIBILITY_UNCONFIRMED` |
| Incomplete session, missing slots, or intraday/opening gap | `DQ_EXPECTED_COMPLETENESS_NOT_ASSESSED`, `DQ_SESSION_INCOMPLETE_SO_FAR`, `DQ_VWAP_SESSION_PARTIAL_SO_FAR`, `DQ_MISSING_EXPECTED_SLOTS_SO_FAR`, `DQ_INTRADAY_GAP_PRECEDING`, `DQ_VWAP_OPENING_GAP` |
| Insufficient recursive burn-in | `DQ_BURN_IN_INCOMPLETE` |
| Quarantined or corrupt row/flag | `DQ_QUARANTINED_OR_CORRUPT_INPUT`, `DQ_INPUT_QUALITY_FLAG_CORRUPT` |
| Unconfirmed/disallowed corporate-action price basis or unhandled ex-date | `DQ_PRICE_BASIS_UNCONFIRMED`, `DQ_PRICE_BASIS_DISALLOWED`, `DQ_CORP_ACTION_STATUS_UNCONFIRMED`, `DQ_UNHANDLED_CORPORATE_ACTION` |
| Point-in-time membership or provenance unverified | `DQ_MEMBERSHIP_NOT_VERIFIED`, `DQ_PROVENANCE_UNRESOLVED` |

## 3. Exact Rule Predicates (Disabled Until Explicitly Configured & Approved)

No default numeric values are baked in; every threshold below is `None` in `default_draft_rule_config()` and must be explicitly populated in an `APPROVED_FOR_RESEARCH` config:

- **`BUY SETUP`** (all enabled predicates required):
  1. `ema_alignment == "UP"` (only when `require_ema_alignment=True`).
  2. `rsi_long_min <= rsi <= rsi_long_max`.
  3. `atr_normalized_ema_spread >= min_abs_atr_norm_ema_spread`.
  4. `relative_volume_same_slot >= min_relative_volume_same_slot`.
  5. `close_price >= session_vwap_proxy` (only when `require_price_vs_vwap_proxy=True`).
- **`SELL SETUP`** (**`informational_only=True` mandatory** in `long_only_cash_mode=True`; mirror predicates).
- **`WAIT`**: Firewall passed, rule enabled & thresholds present, and either conditions not satisfied, required indicators `None`, or a same-direction setup is already active (continuation deduplication).
- **`NO TRADE`**: Firewall blocked OR rule disabled/unapproved OR thresholds unspecified.

## 4. Active Setup Lifecycle, Signal Identity & Immutability

- **Single active setup invariant:** At most one active setup (`BUY SETUP` or `SELL SETUP`) may be open per engine instance at any time. An active setup can **never** be silently replaced or orphaned.
- **Closure priority order** on each subsequent closed bar:
  1. Firewall failure → `invalidated` (`PRIOR_SETUP_INVALIDATED_DQ_FIREWALL`).
  2. Enabled rule invalidation condition breached (`ema_alignment` if `require_ema_alignment=True`, `close_price` vs `vwap_anchor` if `require_price_vs_vwap_proxy=True`, or `rsi` breach) → `invalidated`.
  3. Opposite-direction candidate setup (`SELL SETUP` while `BUY SETUP` active, or vice versa) → `invalidated` (`PRIOR_SETUP_INVALIDATED_OPPOSITE_SETUP`).
  4. Expiry reached (`bar_idx - opened_bar_index >= expiry_bars` completed evaluated bars; `expires_after_bar_start_utc` is the nominal 5m wall-clock slot assuming contiguous 5m bars) → `expired` (`PRIOR_SETUP_EXPIRED`).
- **Same-direction continuation / deduplication:** If an active setup is **not** closed and the current closed bar matches the same direction, the engine keeps the original active setup untouched (same anchor and expiry clock) and emits `WAIT` (`ACTIVE_SETUP_CONTINUATION_DEDUPLICATED`, `active_setup_signal_id=<active_id>`, `supersedes_signal_id=None`).
- **Closing transitions:** `invalidated` and `expired` events carry `supersedes_signal_id=<prior_id>` (and `active_setup_signal_id=None`). Only after closure may a new confirmed setup open on that bar.
- **`forming` state:** Returned only when `bar_is_closed=False` (`WAIT` or `NO TRADE`, `is_closed_bar_immutable=False`); leaves closed-bar state untouched.
- **Content-addressed `signal_id`:** SHA-256 over the complete canonical JSON event payload (all immutable fields except `signal_id` itself — including `data_watermark_utc`, `input_dataset_fingerprint`, `input_features` incl. `close_price`, `firewall_passed`, `reason_codes`, `explanation` incl. `blocking_reason_codes`, `invalidation_conditions`, `confidence`, `supersedes_signal_id`, and `active_setup_signal_id`). Verified on every `SignalRecord.__post_init__` with `allow_nan=False`.

## 5. Durable Append-Only Storage Boundary (`ARCHITECTURE.md` § Phase 4)

- `SignalEngine` remains pure / in-memory and decoupled from disk I/O (matching `FeatureEngine`).
- Durable append-only audit persistence is implemented separately by `SQLiteSignalStore` (`src/fuzzy_journey/signals/store.py`) behind the `SignalStore` protocol:
  - Dedicated SQLite database path (never opens or writes canonical candle DBs).
  - `WAL`, `synchronous=FULL`, `foreign_keys=ON`, `CHECK` constraints (`interval='5m'`, 300s bar duration, `signal_timestamp_utc=bar_end_utc`, lifecycle/firewall invariants), and `BEFORE UPDATE` / `BEFORE DELETE` triggers rejecting mutations on both `signal_runs` and `signal_events`.
  - Atomic `BEGIN IMMEDIATE` / `COMMIT` / `ROLLBACK` transactions, `dry_run=True` validation without file creation, idempotent duplicate replay, conflict rejection on hash/run collisions, batch linkage validation, and `verify_integrity()`.
- No Phase 4 CLI runner is wired to private canonical databases while Data Truth remains `BLOCKED`.

## 6. Confidence Policy

`ConfidenceAssessment.value` is strictly `None` (`calibration_status="NOT_CALIBRATED"`) in all Phase 4 rule evaluations. Setting any numeric confidence value without `calibration_status="INDEPENDENTLY_CALIBRATED"` and a non-empty `calibration_ref` raises `ValueError`.
