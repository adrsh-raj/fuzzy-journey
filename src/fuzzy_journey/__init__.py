"""Fuzzy Journey — AI-assisted NSE cash-equity trading intelligence platform.

Phase 1 data-source and instrument foundation only. Supports Upstox instrument
master loading and historical 5-minute OHLCV retrieval for research. No feature
engineering, signal generation, backtesting, ML models, database storage, or
live order execution is implemented.
"""

__version__ = "0.1.0"
PHASE = "phase-1-data-source-foundation"

__all__ = ["PHASE", "__version__"]
