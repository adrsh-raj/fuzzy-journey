"""Market-data source and instrument foundation package (Phase 1).

Implements provider abstractions, the Upstox read-only historical/instrument
adapter, NSE cash-equity instrument master parsing and resolution, candle
validation, and raw-file/manifest persistence. No database storage, canonical
Phase 2 pipeline, feature engine, or trading signals are implemented here.
"""
