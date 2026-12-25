"""SQLite persistence boundary and split JSON import-source tools.

Importing this package never opens or mutates application data. Runtime code
must construct :class:`SQLiteBackend` after acquiring the process lock.
"""

from .errors import StorageConflictError
from .sqlite_backend import SQLiteBackend

__all__ = ["SQLiteBackend", "StorageConflictError"]
