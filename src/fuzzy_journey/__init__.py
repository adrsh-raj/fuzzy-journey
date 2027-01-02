"""Fuzzy Journey — AI-assisted NSE cash-equity trading intelligence platform.

Phase 0 (repository foundation), Phase 1 (Upstox data-source and instrument
foundation), and Phase 2 (canonical data pipeline backed by local SQLite via
``CanonicalStore``) are completed and merged. Phase 3 / 3.1 (pure-Python,
strictly causal technical feature engine and integrity remediation) is in
progress pending independent review. Phase 4 (`fuzzy_journey.signals`) adds
a deterministic, fail-closed rule-based signal engine skeleton (draft rule
configs disabled by default; data-truth gate still blocked). No backtesting,
ML models, paper trading, or live order execution is implemented.
"""

__version__ = "0.1.0"
PHASE = "phase-3-technical-feature-engine"

__all__ = ["PHASE", "__version__"]
