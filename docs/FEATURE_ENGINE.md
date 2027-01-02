# Technical Feature Engine (`fuzzy_journey.features`)

Phase 3 / 3.1 deterministic, strictly causal, atomic, pure-Python technical feature engine for NSE cash-equity 5-minute canonical candles.

- **Schema version:** `FEATURE_SCHEMA_VERSION = "1.5"` (code-controlled constant)
- **Engine version:** `FEATURE_ENGINE_VERSION = "1.5"` (code-controlled constant)
- **Config-hash version:** `CONFIG_HASH_VERSION = "1.1"`
- **Burn-in policy version:** `BURN_IN_POLICY_VERSION = "1.1"`
- **Series-digest version:** `SERIES_DIGEST_VERSION = "1.0"`
- **Runtime dependencies:** Python 3.11 standard library only (zero Pandas, NumPy, TA-Lib, or database coupling)
- **Status:** Audit hardening and feature-truth remediation are in Draft PR #8 (`fix/e2e-audit-hardening`); the PR is not merged and exact-head CI/review gates must pass before acceptance.
- **Scope:** Descriptive measurements only — **no trading signals, BUY/SELL recommendations, backtesting, ML models, or live order execution**

---

## 1. Public API & Input Contract

Entry points in `src/fuzzy_journey/features/`:

- `FeatureConfig` — frozen configuration dataclass with defensive tuple copying, controlled read-only version properties, default burn-in policy, and SHA-256 `config_hash`.
- `SessionContext` — optional frozen calendar, expected-range, completion-boundary (`session_complete_as_of_utc`), versioned special-session schedule, and quarantine-slot context (reusing Phase 1/2 `ExchangeCalendar` and `SessionSchedule`).
- `FeatureEngine(config=None, *, session_context=None)` — incremental, compute-then-commit **atomic** causal state machine (`.step(candle)`, `.build_summary()`).
- `compute_feature_batch(candles, *, config=None, session_context=None) -> FeatureBatchResult` — returns immutable `records` and auditable `summary`.
- `compute_features(candles, *, config=None, session_context=None) -> tuple[FeatureRecord, ...]` — convenience wrapper returning `records`.

Mandatory input constraints (violating any raises `FeatureInputError` before any state mutation):

- Every item must be a Phase 2 `CanonicalCandle` (no second candle schema).
- `exchange == "NSE"`, `segment == "NSE_EQ"`, `interval == "5m"`.
- Single `instrument_key`, `provider`, `normalization_version`, and `corporate_action_adjustment_status` per batch (`source_raw_sha256` and `source_record_index` may vary across sequential manifests).
- `session_class == "continuous"` only. `closing_auction` and `unclassified_extended` rows are explicitly rejected so auction bars are never mixed into continuous-session indicators.
- Valid UTC ISO 8601 `bar_start_utc` and `bar_end_utc` with exact 5-minute duration (`bar_end_utc - bar_start_utc == 5m`).
- Exact match between `bar_start_utc` converted to `Asia/Kolkata` and both `exchange_local_date` (`YYYY-MM-DD`) and `exchange_local_time` (`HH:MM:SS`).
- **5-minute IST bar-grid alignment (F2):** `minute % 5 == 0`, `second == 0`, `microsecond == 0`.
- **Versioned session schedule & calendar validation (F2, R1, R2, R12, R13, R14, H1/H16/H24):** validates `session_classification_version` and `session_schedule_id` against built-in Phase 1/2 CAS v2 schedules (effective date range + continuous bar-time bounds) or explicit `SessionContext` special-session schedules (`special_schedules` / `ExchangeCalendar.special_sessions`, validated at construction for naive IST `time`, `end >= start`, 5-minute grid alignment, non-empty whitespace-free ID/version, matching effective dates, and no conflicting dual bounds for the same date). **Reserved built-in schedule IDs (all 6 built-in CAS/non-CAS/pre-CAS/unconfirmed IDs plus `special_session_override_v2`) are rejected from `SessionContext.special_schedules` — both at construction and defensively inside `validate_grid_and_session()` — so custom schedules can never bypass built-in CAS eligibility reconciliation (R12).** **Unified special-session CAS trust boundary (R14, H-E, Adv8b, R14-H1..H5):** Branch 1 (`SessionContext.special_schedules`) preserves caller-defined non-reserved schedule IDs, versions, and windows, while Branch 2 (`ExchangeCalendar.special_sessions`) uses Phase 2's built-in `special_session_override_v2` / `"2.0"`; **both branches** enforce identical CAS eligibility rules via `_validate_special_session_cas_eligibility()` — delegating to Phase 2 `resolve_session_schedule()` whenever `SessionContext` declares any CAS metadata **or** `bar_date < 2026-08-03` (requiring `NOT_APPLICABLE` on pre-CAS dates even when unflagged), and on unflagged post-CAS dates (`>= 2026-08-03`) permitting only `{"CONFIRMED_ELIGIBLE", "CONFIRMED_NOT_ELIGIBLE", "NOT_ASSESSED"}` while rejecting impossible `NOT_APPLICABLE`, unknown strings, and internally contradictory confirmed `cas_eligible_status` pairs. **Weekends always require an explicit special-session schedule — membership in `known_trading_dates` alone is rejected (R1).** Built-in schedule IDs are reconciled strictly with `historical_cas_eligibility_status` (and `cas_eligible_status` for confirmed schedules): `nse_eq_pre_cas_v2` → `NOT_APPLICABLE`, `nse_eq_non_cas_v2` → `CONFIRMED_NOT_ELIGIBLE` (`"not_eligible"`), `nse_eq_cas_*_v2` → `CONFIRMED_ELIGIBLE` (`"eligible"`), `nse_eq_unconfirmed_cas_*_v2` → `NOT_ASSESSED` (R2). **Strict authority and trust-boundary types (R13, H-A/B/C/D/G):** `calendar_complete`, `assume_historical_complete`, and `historical_cas_eligibility_confirmed` must be actual `bool`s (no truthy coercion of strings like `"false"` or integers); `holidays` and `known_trading_dates` must be non-string/non-mapping collections of date-only `date` objects (rejecting `datetime`); `expected_from_date`, `expected_to_date`, and `cas_eligible_as_of_date` reject `datetime`; `quarantined_slots_by_date` values must be non-string sequences of `str`. Reports `calendar_validation_status = "VALIDATED"` only with an authoritative calendar (`calendar_complete=True` or valid `known_trading_dates` supplied); otherwise `"NOT_ASSESSED"`.
- **Explicit price-basis & corporate-action contract (`v1.4`):** every candle's `corporate_action_adjustment_status` is resolved strictly via `resolve_price_basis()` (`RAW_UNADJUSTED`, `PROVIDER_ADJUSTED`, `SPLIT_BONUS_ADJUSTED`, `DIVIDEND_ADJUSTED`, `TOTAL_RETURN`, `UNCONFIRMED`). Unknown or mixed price bases raise `FeatureInputError`. Optional `SessionContext.allowed_price_bases` enforces consumer-required bases, and `SessionContext.corporate_action_ex_dates` blocks crossing an unhandled corporate-action ex-date on `RAW_UNADJUSTED` or `UNCONFIRMED` series (`block_unhandled_corporate_actions=True`). Both `FeatureRecord` and `FeatureBatchSummary` expose `price_basis`.
- **AS-OF completion boundary enforcement (R8):** when `SessionContext.session_complete_as_of_utc` is set, every entry point (`FeatureEngine.step`, `compute_feature_batch`, `compute_features`) rejects any candle with `bar_end_utc > session_complete_as_of_utc` before mutating state, guaranteeing `available_at_utc <= session_complete_as_of_utc` and ensuring no slot can be simultaneously observed and `future_pending_slots`.
- Strictly chronological, unique, non-overlapping timestamps (`bar_start_utc(t) >= bar_end_utc(t - 1)`).
- Finite, strictly positive OHLC prices satisfying `high >= max(open, close)`, `low <= min(open, close)`, and `high >= low`; non-negative integer `volume` (and `open_interest` when present).

---

## 2. Default Configuration, Controlled Provenance, & Config Hash (F4)

| Parameter | Default | Output Field / Key |
|---|---:|---|
| `ema_periods` | `(9, 20, 50)` | `ema_by_period[9]`, `ema_by_period[20]`, `ema_by_period[50]` |
| `rsi_period` | `14` | `rsi` |
| `atr_period` | `14` | `atr` |
| `volume_sma_period` | `20` | `volume_sma` (default `volume_sma_20`) |
| `relative_volume_period` | `20` | `relative_volume` (default `relative_volume_20`) |
| `same_slot_volume_lookback` | `20` | Previous-session observations retained per exact IST `HH:MM` slot |
| `same_slot_volume_min_sessions` | `10` | Minimum prior-session observations before same-slot median / relative volume is emitted |
| `return_horizons` | `(1, 3, 6)` | `pct_returns[h]`, `log_returns[h]` |
| `realized_volatility_window` | `20` | `realized_volatility` |
| `volatility_regime_lookback` | `60` | `volatility_regime` |
| `volatility_regime_low_percentile` | `25` | Nearest-rank lower threshold |
| `volatility_regime_high_percentile` | `75` | Nearest-rank upper threshold |
| `ema_alignment_periods` | `(9, 20, 50)` | `ema_alignment` |
| `ema_spread_periods` | `(9, 20)` | `atr_normalized_ema_spread` |
| `min_burn_in_bars` | `None` (resolved `250`) | `burn_in_min_bars`, `burn_in_ready`, `burn_in_status` |

- `ema_periods`, `return_horizons`, `ema_alignment_periods`, and `ema_spread_periods` are defensively copied into validated immutable `tuple`s (non-sequences, strings, and bytes raise `TypeError`).
- **Controlled versions (not caller-settable, R4):** `feature_schema_version`, `feature_engine_version`, `burn_in_policy_version`, and `config_hash_version` are read-only properties backed by module constants. Passing them to `FeatureConfig(...)` raises `TypeError`, and direct construction or `dataclasses.replace(...)` forging any of those versions, SHA-256 format (`config_hash`, `series_input_digest`, `source_raw_sha256`), or mismatched `FeatureBatchSummary.config_hash` / `burn_in_min_bars` raises `ValueError`.
- **`config_hash` specification:** SHA-256 hex digest over UTF-8 compact sorted JSON (`sort_keys=True, separators=(",", ":"), ensure_ascii=True`) of `FeatureConfig.canonical_parameters()`, which includes every behavior-affecting parameter (including resolved `min_burn_in_bars`) and `config_hash_version`. `feature_schema_version`, `feature_engine_version`, and `burn_in_policy_version` are stored as separate provenance fields alongside `config_hash`.

---

## 3. Series Lineage & Minimum Burn-In Policy (F1)

Each `FeatureRecord` records both raw-file provenance (`source_raw_sha256`, `source_record_index`) and **canonical series lineage**:

- `series_id`: `{instrument_key}:{interval}:{normalization_version}:{corporate_action_adjustment_status}`
- `series_start_utc`: `bar_start_utc` of the first continuous bar in this engine run
- `series_bar_count`: 1-based count of continuous bars processed including this bar
- `series_input_digest` (**canonical feature-computation input digest, R7, H11**): 64-character lowercase hex SHA-256 over domain prefix `b"fuzzy-journey:feature-series-v1\n"` followed by one compact sorted JSON line per bar (UTC instants normalized via `bar_start.isoformat()` / `bar_end.isoformat()` so `Z` and `+00:00` match identically; floats via exact round-trip `format(0.0 if v == 0.0 else float(v), ".17g")`).
  - **Included:** `exchange`, `segment`, `instrument_key`, `interval`, `bar_start_utc`, `bar_end_utc`, `exchange_local_date`, `exchange_local_time`, `session_class`, `session_classification_version`, `session_schedule_id`, `corporate_action_adjustment_status`, `open`, `high`, `low`, `close`, `volume`, `open_interest`.
  - **Excluded by design:** raw-file/delivery provenance (`source_raw_sha256`, `source_record_index`, `ingested_at_utc`, `trading_symbol`) so identical observations across re-fetches share one digest, **and** non-arithmetic canonical metadata (`quality_flags`, `canonical_schema_version`), which remain preserved verbatim on each `FeatureRecord`. `series_input_digest` therefore fingerprints numeric/temporal/session computation inputs only, **not** every metadata field on `FeatureRecord`.
- `vwap_session_start_utc` and `vwap_session_bar_count`: reset on every `exchange_local_date` alongside `session_vwap_proxy`.

### First Non-Null vs. Minimum Burn-In Readiness

A recursive indicator's first non-null output (e.g., `EMA50` at bar 50) is seeded entirely by its initial SMA window; computing the same ending candle from 50 bars vs. 260 bars produces different EMA/RSI/ATR values. Phase 3.1 separates:

1. **First non-null value** (individual indicator warm-up complete).
2. **Minimum burn-in readiness** (`burn_in_ready: bool`, `burn_in_status: "BURNING_IN" | "READY"`).

Default formula (`DEFAULT_RECURSIVE_BURN_IN_MULTIPLIER = 5`, `BURN_IN_POLICY_VERSION = "1.1"`):

```text
max(
  5 * max(ema_periods),
  5 * rsi_period + 1,
  5 * atr_period,
  volume_sma_period,
  relative_volume_period + 1,
  max(return_horizons) + 1,
  realized_volatility_window + 1 + volatility_regime_lookback,
)
```

For the default configuration, `effective_min_burn_in_bars == 250` (`5 * 50`), where `EMA50`'s initial SMA seed weight has decayed to $(49/51)^{200} \approx 0.034\%$ and `RSI14`/`ATR14` seed weights are below $10^{-7}$. **This reduces initialization sensitivity only — it does NOT guarantee predictive reliability or statistical significance.**

---

## 4. Exact Indicator Formulas & Warm-Up

Let $t = 0, 1, 2, \dots$ index observed completed `continuous` candles in strict chronological order (1-based bar number $= t + 1$).

### A. Exponential Moving Average (`EMAIndicator`)
$$\alpha = \frac{2}{\text{period} + 1}$$
- Seed at $t = \text{period} - 1$: $\text{EMA}(\text{period} - 1) = \frac{1}{\text{period}} \sum_{i=0}^{\text{period}-1} C_i$.
- For $t \ge \text{period}$: $\text{EMA}(t) = \alpha \cdot C_t + (1 - \alpha) \cdot \text{EMA}(t - 1)$.
- First non-null: `EMA9` bar 9, `EMA20` bar 20, `EMA50` bar 50.

### B. Wilder's RSI (`WilderRSIIndicator`)
- $\Delta_t = C_t - C_{t-1}$ ($t \ge 1$), $G_t = \max(\Delta_t, 0)$, $L_t = \max(-\Delta_t, 0)$.
- Seed at $t = \text{period}$ (**15 closes** for default `14`): arithmetic mean of first `period` gains/losses; Wilder smoothing thereafter.
- Edge cases: both avg `0` → `50.0`; avg loss `0` → `100.0`; avg gain `0` → `0.0`.

### C. Wilder's ATR (`WilderATRIndicator`)
- $t = 0$: $\text{TR}_0 = H_0 - L_0$; $t \ge 1$: $\text{TR}_t = \max(H_t - L_t, |H_t - C_{t-1}|, |L_t - C_{t-1}|)$.
- `prev_close` persists across trading sessions (overnight gaps included).
- Mean seed at bar 14 (`t = 13`); Wilder smoothing thereafter.

`IntradayWilderATRIndicator` is a separate measurement: the first bar of each session contributes only `high - low`, while later bars use the prior close from the same session. Wilder smoothing is retained across sessions, but the overnight close-to-open gap is excluded from this intraday true-range series. The existing `atr` field remains the total ATR including overnight gaps; `atr_intraday` is the gap-excluded counterpart.

### D. Session VWAP Proxy (`session_vwap_proxy`)
> **IMPORTANT LIMITATION — OHLCV Proxy, NOT Transaction-Level VWAP:**  
> Phase 2 canonical storage contains 5-minute OHLCV candles, not individual trade prints. `session_vwap_proxy` approximates intraday VWAP from bar typical price and volume. Every `FeatureBatchSummary.warnings` includes `SESSION_VWAP_PROXY_OHLCV_ONLY`.

- $\text{TP}_t = (H_t + L_t + C_t) / 3$; cumulative totals reset on every `exchange_local_date`.
- Zero-volume bars contribute `0` to numerator and denominator; returns `None` while cumulative session volume is `0`.

### E. Rolling Volume (`RollingVolumeIndicator`)
- `volume_sma` (default `20`): mean of current candle plus previous `19` observed candles (first valid at bar 20).
- `relative_volume` (default `20`): $V_t / \text{mean}(V_{t-20}, \dots, V_{t-1})$ (baseline **excludes** current candle; first valid at bar 21; `None` when baseline mean is `0`).
- `volume_same_slot_median`: median of observed volumes for the exact same session-regime slot identity `same_slot_identity = "{session_class}:{slot_regime}:{HH:MM}"` (where `slot_regime` is `"special_override"` for special/Muhurat sessions and `"regular"` otherwise, isolating CAS and special sessions from regular continuous slots) from up to `same_slot_volume_lookback` preceding sessions (default 20); default minimum is `same_slot_volume_min_sessions` (10) previous-session observations. Missing slots are skipped, not imputed.
- `relative_volume_same_slot`: current slot volume divided by `volume_same_slot_median`; both outputs are `None` until the minimum history exists or when the median is zero. `same_slot_sample_count` and `same_slot_diagnostic` (`"OK"`, `"INSUFFICIENT_HISTORY"`, `"ZERO_MEDIAN_BASELINE"`) expose audit diagnostics directly on `FeatureRecord` (`v1.5`). The current session's observation is evaluated before it is added to history, so it cannot influence its own baseline.

### F. Percentage & Logarithmic Returns (`ReturnsIndicator`)
For $h \in \{1, 3, 6\}$: `pct = close(t)/close(t-h) - 1`, `log = ln(close(t)/close(t-h))`.

`overnight_gap_return` is emitted on the first observed bar of a new exchange-local date as `open_today / previous_session_close - 1` **only when `opening_gap` is `False`** (`v1.5`, preventing a missing opening bar from silently bridging an overnight gap into the first intraday interval). It is `None` on other bars and when the opening bar is missing.

### G. Realized Volatility (`RealizedVolatilityIndicator`)
Unannualized sample std dev (`ddof=1`) over the latest `20` one-bar log returns (first valid at bar 21; units: dimensionless log-return std dev per observed 5m bar).

`IntradayRealizedVolatilityIndicator` calculates close-to-close log returns only when consecutive bars belong to the same exchange-local date. The first bar of each session starts a new return chain and emits no intraday return. The rolling window of completed within-session returns carries across dates, but overnight returns never enter it. `realized_volatility_intraday` is the sample standard deviation (`ddof=1`) of those returns after the configured window is full.

### H. Descriptive Trend & Volatility-Regime Fields

`FeatureRecord` exposes both total and decomposed descriptive measurements: `atr` / `atr_intraday`, `realized_volatility` / `realized_volatility_intraday`, plus `overnight_gap_return` and `intraday_bar_log_return`. These remain measurements only; no signal or trading recommendation is produced.
- `ema_alignment` `(9, 20, 50)`: `"UP"`, `"DOWN"`, or `"MIXED"` (`None` until bar 50).
- `atr_normalized_ema_spread` `(9, 20)`: `(EMA9 - EMA20) / ATR14` (`None` if missing or `ATR14 == 0.0`).
- `volatility_regime`: compares current total realized volatility against strictly **preceding** `60` valid total-volatility observations using exact integer nearest-rank percentiles `rank = (p * n + 99) // 100` (`< p25` → `"LOW"`, `> p75` → `"HIGH"`, else `"NORMAL"`; first valid at bar 81).
- `volatility_regime_intraday`: applies the same thresholds and prior-only rule to `realized_volatility_intraday`. It remains `None` until the intraday volatility window and prior-regime lookback are populated; the first bar of each session is excluded from intraday returns, so overnight gaps cannot enter this regime history.

---

## 5. Expected-Slot Session Completeness (F3)

`FeatureBatchSummary.session_completeness` (`SessionCompletenessReport`) compares expected continuous 5-minute slots from the versioned schedule against observed candles without fabricating any bars:

- Per-session fields (`SessionCompleteness`): `expected_slot_count`, `observed_slot_count`, `missing_opening_slots`, `missing_interior_slots`, `missing_closing_slots` (trailing elapsed slots after the last observed bar; session is not closed while `future_pending_slots` is non-empty), `future_pending_slots`, `quarantined_or_unclassified_slots`, and `status`:
  - `"COMPLETE"`, `"INCOMPLETE"`, `"PRE_OPEN"`, `"IN_PROGRESS"`, `"IN_PROGRESS_INCOMPLETE"`, `"MISSING_SESSION"`, or `"NOT_ASSESSED"`.
- **Zero-observed session lifecycle (R9):**
  - Pre-open or before the first 5m bar closes (`not elapsed`, `future` non-empty): `"PRE_OPEN"` (never `MISSING_SESSION`).
  - In-progress with elapsed slots missing (`elapsed` and `future` both non-empty): `"IN_PROGRESS_INCOMPLETE"` with elapsed slots placed in `missing_opening_slots` and remaining slots in `future_pending_slots` (NOT added to `missing_trading_dates`!).
  - Completed expected session (`not future`, authoritative & boundary known): `"MISSING_SESSION"` and recorded in `missing_trading_dates`.
- **Internal provenance/count & deep-immutability invariants (H3, R11, H-I/J/Q):** `FeatureRecord.__post_init__` enforces `series_bar_count >= 1`, `1 <= vwap_session_bar_count <= series_bar_count`, `burn_in_ready == (series_bar_count >= burn_in_min_bars)`, matching `burn_in_status`, `vwap_session_missing_slots_so_far >= 0`, and defensively copies `input_quality_flags` / `warnings` into `tuple[str, ...]`. `SessionCompleteness.__post_init__` enforces non-negative non-bool `expected_slot_count` / `observed_slot_count` and defensively copies all five `*_slots` collections into `tuple[str, ...]`. `SessionCompletenessReport.__post_init__` defensively copies `missing_trading_dates` (`tuple[str, ...]`) and `sessions` (`tuple[SessionCompleteness, ...]`). `FeatureBatchSummary.__post_init__` defensively copies `intraday_gaps` (`tuple[IntradayGap, ...]`) and `warnings` (`tuple[str, ...]`) **before** asserting `intraday_gap_count == len(intraday_gaps)`, plus `output_count == input_count` and matching `calendar_validation_status` with `session_completeness`. `FeatureBatchResult.__post_init__` defensively copies `records` (`tuple[FeatureRecord, ...]`) and validates `summary`. Bare strings, bytes, mappings, sets, and wrong element types raise `TypeError` across every collection field; `to_dict()` outputs remain detached JSON-compatible dicts/lists.
- **Uncertain edge case (H20):** when `expected_from_date..expected_to_date` is provided without `session_complete_as_of_utc` and an observed bar falls outside that date window, both expected dates and observed dates are evaluated honestly without rejecting the observed bar.
- **Completion-boundary modes (R3 — `completeness_boundary_mode`):**
  - `"AS_OF_UTC"` (`session_complete_as_of_utc` provided): slots with `bar_end_utc <= session_complete_as_of_utc` are elapsed; later slots are `future_pending_slots` (never misreported as missing closing bars).
  - `"DECLARED_HISTORICAL_COMPLETE"` (`assume_historical_complete=True`; mutually exclusive with `session_complete_as_of_utc`): all expected slots are treated as elapsed historical obligations.
  - `"UNSPECIFIED"` (default when neither is supplied): closing-slot and missing-session completeness are **not** assumed; only opening/interior gaps inside observed `[min, max]` are surfaced, `missing_closing_slots` stays `()`, `status` remains `"NOT_ASSESSED"`, and `COMPLETENESS_BOUNDARY_NOT_SPECIFIED` is emitted.
- **Persistent opening-gap semantics without look-ahead (R6):** `vwap_session_opening_gap` is a **persistent session-level causal flag**. Once any opening slot prior to the session's first observed bar is missing, `vwap_session_opening_gap` stays `True` on the first observed bar and every subsequent bar of that session (because `session_vwap_proxy` lacks its opening anchor), resetting to `False` on the next session whose opening bar is present. `vwap_session_missing_slots_so_far` and `vwap_session_completeness_so_far` (`"COMPLETE_SO_FAR"` / `"PARTIAL_SO_FAR"`) remain strictly causal, emitting `SESSION_VWAP_PROXY_PARTIAL_SESSION` when prior slots are missing (and on `FeatureBatchSummary.warnings` whenever any observed session has opening, interior, or closing missing slots).
- When no authoritative calendar is provided, `calendar_validation_status` and `session_completeness.status` are honestly `"NOT_ASSESSED"` and no missing trading sessions are fabricated.

---

## 6. Atomic Execution (F11, R5), No-Lookahead, & Quality Warnings

- **Atomic `FeatureEngine.step()`:** computes every update on cloned indicator instances, a copied SHA-256 hasher, prebuilt `FeatureRecord`, and **pre-staged tracking containers** (`next_intraday_gaps` tuple, `next_observed_by_date` dict copy, `next_schedules_by_date` dict copy via `_stage_tracking_state()`). The final commit block performs **pure reference assignments only** — zero `.append()`, zero dict mutation, zero allocation, zero branches. Non-finite arithmetic overflow (`OverflowError`), staged-container failures, and injected calculation errors leave committed state untouched.
- **No-lookahead:** causal online state machines + `available_at_utc == bar_end_utc`. Automated tests verify prefix, future-modification, and future-append invariance.
- **Propagated warnings & flags:** preserves `input_quality_flags` (`ZERO_VOLUME`, `HIGH_INTRABAR_RANGE_OUTLIER`, etc.); emits `CORPORATE_ACTION_ADJUSTMENT_UNCONFIRMED` (prices are unadjusted), `INTRADAY_GAP_PRECEDING`, `SERIES_BURN_IN_INCOMPLETE`, `SESSION_VWAP_PROXY_PARTIAL_SESSION`, `CALENDAR_VALIDATION_NOT_ASSESSED`, and `MISSING_EXPECTED_TRADING_SESSION` where applicable.

---

## 7. Reproducible Examples

```python
from datetime import date

from fuzzy_journey.data.validation.candles import ExchangeCalendar
from fuzzy_journey.features import FeatureConfig, SessionContext, compute_feature_batch

ctx = SessionContext(
    calendar=ExchangeCalendar(known_trading_dates=frozenset({date(2026, 7, 1)})),
    expected_from_date=date(2026, 7, 1),
    expected_to_date=date(2026, 7, 1),
)
result = compute_feature_batch(continuous_candles, config=FeatureConfig(), session_context=ctx)
summary = result.summary.to_dict()
latest = result.records[-1].to_dict()
```

Upstox-derived canonical data remains strictly for the account holder's private local research under the documented [Upstox API Usage Policy](DATA_LICENSE_AND_PROVENANCE.md).
