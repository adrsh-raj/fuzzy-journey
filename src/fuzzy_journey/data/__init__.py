"""Market-data source, instrument, validation, canonical, and storage package (Phases 1-2).

Implements provider abstractions, the Upstox read-only historical/instrument
adapter, NSE cash-equity instrument master parsing and resolution, candle
validation with CAS v2.0 schedules, raw-file/manifest persistence, row-level
canonical normalization with quarantine, and the local SQLite CanonicalStore
behind a PostgreSQL-replaceable protocol. No PostgreSQL deployment, feature
engine, or trading signals are implemented here.
"""
