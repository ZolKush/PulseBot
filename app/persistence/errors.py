"""Persistence failures shared by SQLite runtime and split JSON source tools."""

from .snapshots import BackendSnapshot


class PersistenceError(RuntimeError):
    """Base class for persistence failures."""


class SchemaError(PersistenceError):
    """A persisted document does not match its declared schema."""


class StorageConflictError(PersistenceError):
    """The on-disk revision or target layout conflicts with the operation."""


class CommittedTransactionError(PersistenceError):
    """The caller must publish the committed snapshot even if a later hook failed."""

    def __init__(self, snapshot: BackendSnapshot) -> None:
        self.snapshot = snapshot
        super().__init__(
            f"transaction {snapshot.transaction_id} is durably committed but a later step failed; "
            "the mutation must not be retried"
        )


class MigrationError(PersistenceError):
    """The split JSON to SQLite migration cannot proceed safely."""


class DuplicateJsonKeyError(SchemaError):
    """A JSON object contains a duplicate key."""
