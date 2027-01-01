"""Phase 2 canonical storage interfaces and default local SQLite backend."""

from fuzzy_journey.data.storage.base import CanonicalStore
from fuzzy_journey.data.storage.sqlite_store import SQLiteCanonicalStore

__all__ = [
    "CanonicalStore",
    "SQLiteCanonicalStore",
]
