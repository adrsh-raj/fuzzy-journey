# Technical Feature Engine (`fuzzy_journey.features`)

Phase 3 deterministic, strictly causal, pure-Python technical feature engine for NSE cash-equity 5-minute canonical candles.

- **Schema version:** `FEATURE_SCHEMA_VERSION = "1.0"`
- **Engine version:** `FEATURE_ENGINE_VERSION = "1.0"`
- **Runtime dependencies:** Python 3.11 standard library only (zero Pandas, NumPy, TA-Lib, or database coupling)
- **Scope:** Descriptive measurements only — **no trading signals, BUY/SELL recommendations, backtesting, ML models, or live order execution**

---

## 1. Public API & Input Contract

Entry points in `src/fuzzy_journey/features/`:

- `FeatureConfig` — frozen configuration dataclass with validation.
- `FeatureEngine` — incremental one-bar-at-a-time causal state machine (`.step(candle)`, `.build_summary()`).
- `compute_feature_batch(candles, *, config=None) -> FeatureBatchResult` — returns immutable `records` and auditable `summary`.
- `compute_features(candles, *, config=None) -> tuple[FeatureRecord, ...]` — convenience wrapper returning `records`.

Mandatory input constraints (violating any raises `FeatureInputError`):

- Every item must be a Phase 2 `CanonicalCandle` (no second candle schema).
- `exchange == "NSE"`, `segment == "NSE_EQ"`, `interval == "5m"`.
- Single `instrument_key`, `provider`, `normalization_version`, and `corporate_action_adjustment_status` per batch (`source_raw_sha256` and `source_record_index` may vary across sequential manifests).
- `session_class == "continuous"` only. `closing_auction` and `unclassified_extended` rows are explicitly rejected so auction bars are never mixed into continuous-session indicators.
- Valid UTC ISO 8601 `bar_start_utc` and `bar_end_utc` with exact 5-minute duration (`bar_end_utc - bar_start_utc == 5m`).
- Strictly chronological, unique, non-overlapping timestamps (`bar_start_utc(t) >= bar_end_utc(t - 1)`). Duplicate, out-of-order, and overlapping bars raise `FeatureInputError`.
- Finite, strictly positive OHLC prices satisfying `high >= max(open, close)`, `low <= min(open, close)`, and `high >= low`; non-negative integer `volume` (and `open_interest` when present); non-empty `exchange_local_date`.

---

## 2. Default Configuration (`FeatureConfig`)

| Parameter | Default | Output Field / Key |
|---|---:|---|
| `ema_periods` | `(9, 20, 50)` | `ema_by_period[9]`, `ema_by_period[20]`, `ema_by_period[50]` |
| `rsi_period` | `14` | `rsi` |
| `atr_period` | `14` | `atr` |
| `volume_sma_period` | `20` | `volume_sma` (default `volume_sma_20`) |
| `relative_volume_period` | `20` | `relative_volume` (default `relative_volume_20`) |
| `return_horizons` | `(1, 3, 6)` | `pct_returns[h]`, `log_returns[h]` |
| `realized_volatility_window` | `20` | `realized_volatility` |
| `volatility_regime_lookback` | `60` | `volatility_regime` |
| `volatility_regime_low_percentile` | `25` | Nearest-rank lower threshold |
| `volatility_regime_high_percentile` | `75` | Nearest-rank upper threshold |
| `ema_alignment_periods` | `(9, 20, 50)` | `ema_alignment` |
| `ema_spread_periods` | `(9, 20)` | `atr_normalized_ema_spread` |

`ema_alignment_periods` and `ema_spread_periods` must be strictly ascending and present in `ema_periods`. `realized_volatility_window` must be `>= 2` (for `ddof=1`).

---

## 3. Exact Formulas & Warm-Up Behavior

Let $t = 0, 1, 2, \dots$ index observed completed `continuous` candles in strict chronological order (1-based bar number $= t + 1$).

### A. Exponential Moving Average (`EMAIndicator`)

$$\alpha = \frac{2}{\text{period} + 1}$$

- Seed at $t = \text{period} - 1$: $\text{EMA}(\text{period} - 1) = \frac{1}{\text{period}} \sum_{i=0}^{\text{period}-1} C_i$
- For $t \ge \text{period}$: $\text{EMA}(t) = \alpha \cdot C_t + (1 - \alpha) \cdot \text{EMA}(t - 1)$
- Warm-up (`None`): `EMA9` before bar 9 (`t < 8`), `EMA20` before bar 20 (`t < 19`), `EMA50` before bar 50 (`t < 49`).

### B. Wilder's RSI (`WilderRSIIndicator`)

- Close-to-close change: $\Delta_t = C_t - C_{t-1}$ ($t \ge 1$), $G_t = \max(\Delta_t, 0)$, $L_t = \max(-\Delta_t, 0)$.
- Seed at $t = \text{period}$ (requires `period + 1` closes, i.e., **15 closes** for default `period = 14`):
  $\bar{G} = \frac{1}{p}\sum_{i=1}^{p} G_i$, $\bar{L} = \frac{1}{p}\sum_{i=1}^{p} L_i$.
- Wilder smoothing ($t > \text{period}$):
  $\bar{G}_t = \frac{\bar{G}_{t-1}(p - 1) + G_t}{p}$, $\bar{L}_t = \frac{\bar{L}_{t-1}(p - 1) + L_t}{p}$.
- Value:
  - If $\bar{G} = 0$ and $\bar{L} = 0$: `50.0`
  - Else if $\bar{L} = 0$: `100.0`
  - Else if $\bar{G} = 0$: `0.0`
  - Else: $100 - \frac{100}{1 + \bar{G}/\bar{L}}$
- Warm-up (`None`): default `RSI14` returns `None` for bars 1–14 (`t < 14`).

### C. Wilder's ATR (`WilderATRIndicator`)

- True range:
  - $t = 0$: $\text{TR}_0 = H_0 - L_0$
  - $t \ge 1$: $\text{TR}_t = \max(H_t - L_t, |H_t - C_{t-1}|, |L_t - C_{t-1}|)$
- **`prev_close` persists across trading sessions**, so overnight price gaps on the opening bar of a new session are included in true range.
- Seed at $t = \text{period} - 1$ (bar 14 / `t = 13` for default `14`): $\text{ATR} = \frac{1}{p}\sum_{i=0}^{p-1}\text{TR}_i$.
- Wilder smoothing ($t \ge \text{period}$): $\text{ATR}_t = \frac{\text{ATR}_{t-1}(p - 1) + \text{TR}_t}{p}$.

### D. Session VWAP Proxy (`session_vwap_proxy`)

> **IMPORTANT LIMITATION — OHLCV Proxy, NOT Transaction-Level VWAP:**  
> Phase 2 canonical storage contains 5-minute OHLCV candles, not individual trade prints. `session_vwap_proxy` approximates intraday VWAP from bar typical price and volume. It must not be treated as exact exchange trade-level VWAP. Every `FeatureBatchSummary.warnings` includes `SESSION_VWAP_PROXY_OHLCV_ONLY`.

- Typical price: $\text{TP}_t = \frac{H_t + L_t + C_t}{3}$
- Cumulative totals reset whenever `exchange_local_date` changes:
  $$\text{session\_vwap\_proxy}(t) = \frac{\sum_{i \in \text{session}, i \le t} \text{TP}_i \cdot V_i}{\sum_{i \in \text{session}, i \le t} V_i}$$
- Zero-volume bars contribute `0` to both numerator and denominator.
- Returns `None` while cumulative session volume is `0`.

### E. Rolling Volume (`RollingVolumeIndicator`)

- `volume_sma` (default `volume_sma_20`): mean of current candle plus the previous `sma_period - 1` observed candles (first valid at bar 20 / `t = 19`).
- `relative_volume` (default `relative_volume_20`):
  $$\text{relative\_volume}(t) = \frac{V_t}{\frac{1}{p}\sum_{i=t-p}^{t-1} V_i}$$
  The baseline **excludes** the current candle. First valid at bar 21 (`t = 20`). Returns `None` during warm-up or when the preceding baseline mean is `0`.

### F. Percentage & Logarithmic Returns (`ReturnsIndicator`)

For each horizon $h \in \{1, 3, 6\}$:

- $\text{pct\_return}(h, t) = \frac{C_t}{C_{t-h}} - 1$
- $\text{log\_return}(h, t) = \ln\!\left(\frac{C_t}{C_{t-h}}\right)$
- First valid at $t = h$ (bars 2, 4, and 7 for horizons 1, 3, and 6).

### G. Realized Volatility (`RealizedVolatilityIndicator`)

- Uses 1-bar log returns $r_t = \ln(C_t / C_{t-1})$ (computed internally, independent of `return_horizons`).
- Sample standard deviation (`ddof = 1`) over the latest `window` (default `20`) 1-bar log returns, including the current completed bar:
  $$\sigma_t = \sqrt{\frac{1}{W - 1}\sum_{i=t-W+1}^{t} (r_i - \bar{r}_t)^2}$$
- **Unannualized:** units are dimensionless log-return standard deviation per observed 5-minute bar.
- Warm-up: requires `window + 1` closes (**21 closes / `t = 20`** for default `20`).

### H. Descriptive Trend & Volatility-Regime Fields

Descriptive measurements only — **not** buy/sell signals.

- `ema_alignment` (default triple `(9, 20, 50)`):
  - `"UP"` if `EMA9 > EMA20 > EMA50`
  - `"DOWN"` if `EMA9 < EMA20 < EMA50`
  - `"MIXED"` otherwise
  - `None` if any required EMA is `None` (first valid at bar 50 / `t = 49`).
- `atr_normalized_ema_spread` (default pair `(9, 20)`):
  - `(EMA9 - EMA20) / ATR14`
  - `None` if either EMA is `None`, `ATR14` is `None`, or `ATR14 == 0.0`.
- `volatility_regime` (default `lookback = 60`, percentiles `25` and `75`):
  - Compares current `realized_volatility` strictly against the **preceding 60 valid realized-volatility observations, excluding the current observation**.
  - Nearest-rank percentile uses exact integer ceiling arithmetic `rank = (percentile * n + 99) // 100` (avoiding floating-point ceiling drift such as `14 / 100 * 100`), indexed at `rank - 1`.
  - `< p25` → `"LOW"`
  - `> p75` → `"HIGH"`
  - Otherwise (including `== p25` and `== p75`) → `"NORMAL"`
  - First valid at bar 81 (`t = 80`: 21 closes for the 1st RV plus 60 prior valid RVs).

---

## 4. Session Continuity, Gaps, & Data-Quality Warnings

- **Cross-session continuity:** EMA, RSI, ATR, rolling volume, returns, realized volatility, and volatility regime continue chronologically across trading days. **Only `session_vwap_proxy` resets on each `exchange_local_date`.**
- **Intraday gaps:** When two consecutive bars share the same `exchange_local_date` and `bar_start_utc(t) > bar_end_utc(t - 1)`, no bar is fabricated or interpolated. Instead, `preceding_intraday_gap=True` and `INTRADAY_GAP_PRECEDING` are attached to bar `t`, and an `IntradayGap` entry is recorded in `FeatureBatchSummary.intraday_gaps`. Rolling windows count observed bars only. Overnight date changes are **not** flagged as intraday gaps.
- **Quality-flag propagation:** Input `CanonicalCandle.quality_flags` (e.g., `ZERO_VOLUME`, `HIGH_INTRABAR_RANGE_OUTLIER`, `NON_EXCHANGE_SOURCE_OFFSET`) are preserved sorted and unique in `FeatureRecord.input_quality_flags`.
- **Corporate-action limitation:** Historical prices are **not** adjusted for splits, bonuses, or dividends. When `corporate_action_adjustment_status == "unconfirmed"`, `CORPORATE_ACTION_ADJUSTMENT_UNCONFIRMED` is emitted on every `FeatureRecord.warnings` and on `FeatureBatchSummary.warnings`.

---

## 5. Availability Timestamps & No-Lookahead Guarantees

- Every `FeatureRecord` preserves full Phase 2 provenance (`instrument_key`, `provider`, `source_raw_sha256`, `source_record_index`, `normalization_version`, `canonical_schema_version`, `session_schedule_id`, `historical_cas_eligibility_status`) alongside `feature_schema_version` and `feature_engine_version`.
- `available_at_utc` is enforced to equal `bar_end_utc` (never `bar_start_utc`): a feature incorporating bar `t` is only observable after bar `t` closes.
- Every indicator is implemented as a strictly causal online state machine; bar `t` cannot read bar `t + 1` by construction (no centered windows, no backward fills, no full-dataset normalization).
- Automated regression tests (`tests/unit/test_feature_engine.py::test_no_lookahead_future_modification_and_append`) assert that:
  1. Running on `candles[:k]` equals `full[:k]`.
  2. Dramatically altering `candles[k:]` leaves `[:k]` identical.
  3. Appending extra future candles leaves all prior records identical.

---

## 6. Reproducible Usage Examples

Pure Python (no database):

```python
from fuzzy_journey.features import FeatureConfig, compute_feature_batch

result = compute_feature_batch(continuous_candles, config=FeatureConfig())
summary = result.summary.to_dict()
latest = result.records[-1].to_dict()
```

Reading from local Phase 2 SQLite storage (always filter to `session_class="continuous"`):

```python
from pathlib import Path

from fuzzy_journey.data.storage import SQLiteCanonicalStore
from fuzzy_journey.features import compute_feature_batch

store = SQLiteCanonicalStore(Path("data/canonical/fuzzy_journey.sqlite3"))
try:
    candles = store.fetch_canonical_candles(
        instrument_key="NSE_EQ|INE002A01018",
        session_class="continuous",
        normalization_version="1.0",
    )
    result = compute_feature_batch(candles)
finally:
    store.close()
```

Upstox-derived canonical data remains strictly for the account holder's private local research under the documented [Upstox API Usage Policy](DATA_LICENSE_AND_PROVENANCE.md).
