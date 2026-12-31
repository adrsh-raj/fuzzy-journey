# Fuzzy Journey — AI-Assisted Equity Trading Intelligence

**Status:** Phase 0 completed (PR #1 merged on 2026-12-31) / Phase 1 authorized by owner on 2026-12-31 — implementation may begin  
**Market:** Indian NSE cash equities  
**Primary timeframe:** 5-minute bars  
**Initial mode:** Research, backtesting, and paper trading only  
**Execution:** No live order placement in the initial release

## 1. Product objective

Build a reproducible, evidence-driven decision-support system for NSE cash equities. It ingests licensed historical and live market data, computes deterministic market features, detects candidate setups, estimates calibrated outcome probabilities, explains each signal, and records human review/overrides.

The product must be honest about uncertainty. It must be able to say **NO TRADE**. A detected setup is not a guaranteed prediction or a recommendation to transact.

## 2. Initial scope and non-goals

### In scope
- NSE cash-equity instruments only; begin with a configurable, liquid watchlist.
- Five-minute OHLCV as the canonical initial bar interval.
- Historical data ingestion, validation, normalization, and reproducible storage.
- Deterministic technical features (EMA, RSI, VWAP where session data supports it, ATR, volume and volatility features).
- Rule-based baseline signals before any machine-learning model.
- Event-driven, no-lookahead backtesting with realistic costs and explicit execution assumptions.
- Walk-forward / chronological validation and out-of-sample reporting.
- Paper-trading signal monitoring.
- Human review, rationale, override/veto, and AI-versus-human outcome scorecards.
- Data provenance, signal audit trail, tests, and documentation.

### Explicitly out of scope for initial release
- F&O, options, futures, commodities, crypto, and cross-asset allocation.
- Live order execution, broker order placement, auto-trading, or custody of funds.
- Claims of guaranteed returns or production readiness based only on in-sample backtests.
- Historical order-book reconstruction unless a properly licensed source is procured.
- LLM-generated trade decisions. LLMs may later summarize evidence, but must not invent numeric features or override risk gates.

## 3. System architecture

```text
Licensed Market Data Sources
          |
          v
Ingestion Adapters (historical + live)
          |
          v
Raw Immutable Data / Provenance
          |
          v
Validation & Canonicalization
          |
          v
PostgreSQL (+ TimescaleDB when justified)
          |
          +----------------------------+
          |                            |
          v                            v
Feature Computation              Data Quality Monitor
          |
          v
Setup / Signal Engine (deterministic baseline)
          |
          v
Signal & Evidence Store
          |
          +-----------------------------+
          |                             |
          v                             v
Backtest / Validation             Human Review Interface
          |                             |
          +--------------+--------------+
                         v
               Evaluation & Scorecards
                         |
                         v
              Paper-trading Monitor
```

Keep the first implementation modular and simple. Do not introduce Kafka, distributed services, deep learning, or complex infrastructure until measured throughput or reliability requires them.

## 4. Proposed repository layout

Adapt to the actual implementation only after documenting the chosen stack.

```text
.
├── ARCHITECTURE.md
├── README.md
├── pyproject.toml
├── .env.example
├── .gitignore
├── configs/
│   ├── instruments.yaml
│   └── strategy.yaml
├── docs/
│   ├── DATA_DICTIONARY.md
│   ├── DATA_LICENSE_AND_PROVENANCE.md
│   ├── BACKTESTING_POLICY.md
│   └── DECISIONS/
├── src/
│   └── fuzzy_journey/
│       ├── config/
│       ├── data/
│       │   ├── providers/
│       │   ├── ingestion/
│       │   ├── validation/
│       │   └── storage/
│       ├── features/
│       ├── signals/
│       ├── backtest/
│       ├── evaluation/
│       ├── human_review/
│       └── reporting/
├── tests/
│   ├── unit/
│   ├── integration/
│   └── regression/
├── scripts/
└── reports/
```

## 5. Phased delivery and acceptance gates

### Phase 0 — Architecture and repository foundation

**Status:** Completed. Repository foundation is merged into `main` via PR #1. The merge commit and both final CI runs are recorded in the PR history.
- Record product scope, non-goals, data policy, and engineering rules.
- Choose Python version, dependency management, linting, typing, and test framework.
- Add README, pyproject, .gitignore, safe environment template, CI, and minimal package skeleton.
- No broker secrets or real credentials in Git.

**Gate:** clean install, lint/type checks, and tests pass; architecture and setup instructions are reproducible.

### Phase 1 — Data-source and instrument foundation

**Status:** Authorized by owner on 2026-12-31; implementation may begin. Acceptance gate remains pending.
- Confirm permitted provider, API entitlements, NSE cash instruments, symbol/token mapping, timestamps/timezone, corporate actions, and historical retention.
- Implement provider interface and one provider adapter only after confirming its current API contract.
- Support 5-minute historical OHLCV first; document rate limits, missing bars, adjustment policy, and licensing.
- Never scrape or redistribute market data in breach of provider terms.

**Gate:** a reproducible sample dataset with provenance, schema validation, gap/duplicate checks, and provider contract tests. No secret values committed.

### Phase 2 — Canonical data pipeline
- Normalize timestamps to Asia/Kolkata for exchange sessions and store UTC consistently where appropriate.
- Define canonical candle schema: instrument, interval, start/end timestamp, OHLC, volume, source, ingestion time, adjustment status.
- Validate OHLC invariants, duplicates, gaps, session boundaries, zero/missing volume, and outliers.
- Preserve immutable raw source records and make transformations reproducible.

**Gate:** deterministic ingestion is idempotent; bad records are quarantined and reported rather than silently repaired.

### Phase 3 — Technical feature engine
- Implement EMA, RSI, ATR, session VWAP, rolling volume, returns, volatility, and trend/regime descriptors.
- Define warm-up behavior, null handling, session reset rules, and exact formulas.
- Features must use only data available at the decision timestamp.
- Unit-test against hand-calculated fixtures and an independent reference.

**Gate:** feature values reproduce exactly on fixed fixtures; no future data access.

### Phase 4 — Signal engine and explanations
- Begin with transparent, configurable rules; no ML initially.
- Output BUY SETUP, SELL SETUP (informational only in cash-market long-only mode), WAIT, or NO TRADE.
- Store signal timestamp, data watermark, features, rule/version, reason codes, invalidation conditions, and confidence only if calibrated.
- Signals are emitted only after the relevant 5-minute candle is complete.
- Distinguish forming, confirmed, invalidated, and expired signal states.

**Gate:** deterministic replay produces identical signals; every signal has an auditable explanation and no-lookahead tests.

### Phase 5 — Backtesting and validation
- Build event-driven backtests with next-bar execution by default; do not assume fills at the same closing price that generated the signal.
- Include brokerage, taxes/fees, spread, slippage, liquidity constraints, and conservative fill assumptions; configure costs from documented sources.
- Handle corporate actions and survivorship bias; use point-in-time universe membership when evaluating a universe.
- Split data chronologically: development, validation, and untouched test periods. Add walk-forward evaluation.
- Report trade count, net returns, drawdown, exposure, turnover, hit rate, expectancy, profit factor, and benchmark comparison.
- Include sensitivity analysis and regime/stock breakdowns. Avoid optimizing repeatedly on the final test set.

**Gate:** reproducible reports, leakage tests, adequate sample size, baselines, costs, and out-of-sample results. A profitable in-sample result alone fails the gate.

### Phase 6 — Human-in-the-loop evaluation
- Capture human view, rationale, timestamp, confidence, approve/reject/hold/veto, and later outcome.
- Keep human assessment separate from model probability; do not blend arbitrary human weights into a score.
- Measure AI-only, human-only, and combined policy outcomes with time-aligned decisions and controlled evaluation.
- Track overrides and disagreement without retrospective edits.

**Gate:** immutable audit history and a scorecard that avoids look-ahead and selection bias.

### Phase 7 — Paper trading and monitoring
- Consume permitted live data and generate signals without placing orders.
- Monitor data freshness, missing bars, latency, signal frequency, drift, and simulated execution.
- Add kill switch and stale-data/no-trade behavior.
- Compare paper results to backtest expectations.

**Gate:** stable paper operation through a pre-defined evaluation window; no live order execution.

### Phase 8 — Research expansion (separate approval)
- Evaluate order-book data only after provider licensing, permitted retention, historical availability, and data quality are established.
- Explore ML probability calibration and market-regime models only against the validated baseline.
- Any F&O, commodity, or live execution work requires a separate scope, risk review, legal/compliance review, and explicit owner approval.

## 6. Non-negotiable quantitative integrity

1. No look-ahead bias: no future candle, future high/low, future indicator value, or revised data available after decision time may affect a signal.
2. No repainting: closed-bar signals are immutable unless explicitly marked as corrected source data, with an audit record.
3. No leakage: scaling, feature selection, and model fitting occur within each training fold only.
4. No survivorship bias: document the universe selection method and delisted instruments where data permits.
5. No unrealistic fills: signal close is not automatically a fill; use conservative next-bar or quote-based execution.
6. No hidden costs: include all known transaction costs and stress-test slippage.
7. No cherry-picking: preserve failed experiments and report all evaluated configurations.
8. No performance claim without out-of-sample validation, adequate sample size, and uncertainty disclosure.
9. No signal when market data is stale, corrupt, incomplete, or outside configured sessions.
10. No live execution in the initial project.

## 7. Security and repository safety

- Secrets only in local environment or a secrets manager; commit only placeholder names in `.env.example`.
- Never log access tokens, API keys, account identifiers, or personal data.
- Pin dependencies and use a lock file.
- Do not commit downloaded licensed market data unless the licence explicitly permits it.
- Never run destructive Git commands: `git reset`, `git clean`, `git stash`, `git checkout`, `git rebase`, `git merge`, `git pull`, or force-push.
- Do not overwrite or delete user-authored files. Inspect before modifying.
- Work on a dedicated feature branch. Push the branch and open a PR; do not merge it.
- Keep commits small, descriptive, and attributable.

## 8. Definition of done for every phase

Every phase must deliver:
- Scope and changed-file summary.
- Exact commands run and their results.
- Unit/integration/regression test results.
- Data and security implications.
- Known limitations and unresolved risks.
- Reproducible local run instructions.
- Evidence for every acceptance-gate claim.

If a check cannot be run, report it as NOT RUN; never claim it passed. Do not start the next phase until the owner reviews and authorizes the phase gate.

## 9. Immediate next action

**Phase 0 is completed** and merged into `main` via PR #1. **Phase 1 is authorized** by the owner on 2026-12-31. Implement only the Phase 1 data-source and instrument foundation. Do not begin Phase 2, feature engineering, signal generation, backtesting, ML training, or live order execution without separate explicit authorization.
