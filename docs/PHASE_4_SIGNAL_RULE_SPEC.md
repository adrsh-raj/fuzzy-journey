# Phase 4 — Signal Rule Specification (`v0.1.0-draft`, `DRAFT_UNAPPROVED`)

> **WARNING — UNAPPROVED / DISABLED BY DEFAULT:**
> This document defines the **transparent, rule-based** Phase 4 signal specification and its mandatory fail-closed data-quality firewall (`fuzzy_journey.signals`). **No predictive thresholds are approved or enabled by default.** `default_draft_rule_config()` sets `approval_status="DRAFT_UNAPPROVED"`, `enabled=False`, and every threshold parameter to `None` — returning **`NO TRADE`** (`RULE_CONFIG_UNAPPROVED_DISABLED`) until a founder-approved configuration is explicitly supplied after Data Truth gates pass.

- **Schema version:** `SIGNAL_SCHEMA_VERSION = "1.0"`
- **Engine version:** `SIGNAL_ENGINE_VERSION = "1.0"`
- **Firewall policy version:** `FIREWALL_POLICY_VERSION = "1.0"`
- **Config-hash version:** `SIGNAL_CONFIG_HASH_VERSION = "1.0"`
- **Mode:** Long-only NSE cash equity (`SELL SETUP` is **informational only** — never shorting, never order placement, zero ML).

---

## 1. Input Contract & Warm-Up

Consumes completed 5-minute `FeatureRecord` snapshots from `fuzzy_journey.features` (`FEATURE_SCHEMA_VERSION = "1.5"`) paired with an explicit `DataQualityContext`:

- **Required warm-up / burn-in:** `record.burn_in_ready == True` (`series_bar_count >= 250` bars for default `FeatureConfig`, ensuring `EMA(50)` seed weight ≤ `0.034%` and `RSI(14)` / `ATR(14)` seed weights < `1e-7`).
- **Required upstream indicators (when rule is enabled):** `ema_alignment`, `rsi`, `atr_normalized_ema_spread`, `relative_volume_same_slot` (requires ≥ `same_slot_volume_min_sessions = 10` prior sessions at the same IST slot), `session_vwap_proxy` (OHLCV typical-price proxy — **not** transaction-level VWAP), and `close_price` (when `require_price_vs_vwap_proxy=True`).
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

- **`BUY SETUP`** (all required):
  1. `ema_alignment == "UP"` (if `require_ema_alignment=True`): `EMA(9) > EMA(20) > EMA(50)`.
  2. `rsi_long_min <= rsi <= rsi_long_max`.
  3. `atr_normalized_ema_spread >= min_abs_atr_norm_ema_spread`, where `atr_normalized_ema_spread = (EMA9 - EMA20) / ATR14`.
  4. `relative_volume_same_slot >= min_relative_volume_same_slot` (prior-session same-IST-slot median baseline; causal).
  5. `close_price >= session_vwap_proxy` (if `require_price_vs_vwap_proxy=True`).
- **`SELL SETUP`** (**`informational_only=True` mandatory** in `long_only_cash_mode=True`; mirror predicates):
  1. `ema_alignment == "DOWN"`.
  2. `rsi_short_min <= rsi <= rsi_short_max`.
  3. `atr_normalized_ema_spread <= -min_abs_atr_norm_ema_spread`.
  4. `relative_volume_same_slot >= min_relative_volume_same_slot`.
  5. `close_price <= session_vwap_proxy` (if `require_price_vs_vwap_proxy=True`).
- **`WAIT`**: Firewall passed, rule enabled & thresholds present, but setup predicates are not satisfied (or required indicators are `None`).
- **`NO TRADE`**: Firewall blocked OR rule disabled/unapproved OR thresholds unspecified.

## 4. Lifecycle States, Invalidation, Expiry & Immutability

- **`forming`**: Returned only when `bar_is_closed=False`. Action is restricted to `WAIT` or `NO TRADE` (never `BUY SETUP` / `SELL SETUP`), `is_closed_bar_immutable=False`, and closed-bar engine state is untouched.
- **`confirmed`**: Emitted only on closed bars (`bar_is_closed=True`), `signal_timestamp_utc == bar_end_utc`, `is_closed_bar_immutable=True`. Never mutated in place.
- **`invalidated`**: Emitted as a **new immutable ledger event** linked via `supersedes_signal_id` when a subsequent closed bar causes:
  - firewall failure (`PRIOR_SETUP_INVALIDATED_DQ_FIREWALL`);
  - `ema_alignment` flip (`PRIOR_SETUP_INVALIDATED_EMA_ALIGNMENT`);
  - `close_price` crossing the setup's `session_vwap_proxy` anchor (`PRIOR_SETUP_INVALIDATED_BELOW_VWAP_PROXY` / `PRIOR_SETUP_INVALIDATED_ABOVE_VWAP_PROXY`);
  - `rsi` breaching `rsi_long_min` (for `BUY SETUP`) or `rsi_short_max` (for `SELL SETUP`).
- **`expired`**: Emitted as a **new immutable ledger event** linked via `supersedes_signal_id` after `expiry_bars` completed bars (default `3`, recorded in `expires_after_bars` and `expires_after_bar_start_utc`).

## 5. Confidence Policy

`ConfidenceAssessment.value` is strictly `None` (`calibration_status="NOT_CALIBRATED"`) in all Phase 4 rule evaluations. Setting any numeric confidence value without `calibration_status="INDEPENDENTLY_CALIBRATED"` and a non-empty `calibration_ref` raises `ValueError`.
