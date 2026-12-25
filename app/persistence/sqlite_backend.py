"""Transactional SQLite persistence behind the application repository boundary."""

from __future__ import annotations

import contextlib
import copy
import json
import os
import sqlite3
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Literal

from .errors import CommittedTransactionError, SchemaError, StorageConflictError
from .io import decode_json, fsync_directory, secure_directory, tighten_file_permissions
from .layout import STORE_SPECS, ZABBIX_ALERTS_KEY, ZABBIX_ALERTS_STORE, default_store_data
from .locking import StateLock
from .patches import AuditAppend, StorePatch
from .schema import validate_store_data
from .snapshots import BackendSnapshot, StoreSnapshot
from .sqlite_records import read_store, read_zabbix_alerts, write_patch, write_store, write_zabbix_alerts
from .sqlite_schema import (
    ACTIVE_RECIPIENT_INDEX,
    ARCHIVE_TABLES,
    DATABASE_FILENAME,
    INDEXED_STORES,
    SCHEMA_VERSION,
    create_schema,
)
from .unit_of_work import UnitOfWork


class SQLiteBackend:
    """One SQL transaction publishes entities, delivery state and revisions.

    Construction and imports never create files. SQLite owns crash recovery;
    startup must still acquire the whole-process lock before calling snapshot.
    The rollback journal with synchronous EXTRA also syncs journal deletion.
    After startup validation, runtime_only restricts snapshots and commits to
    active data. Read-only inspection always checks the complete v1 layout.
    """

    def __init__(
        self,
        data_root: Path | str,
        *,
        database_path: Path | str | None = None,
        busy_timeout: float = 5,
        failpoint: Callable[[str], None] | None = None,
        runtime_only: bool = False,
    ) -> None:
        self.data_root = Path(data_root).resolve()
        self.database_path = (
            Path(database_path).resolve() if database_path is not None else self.data_root / DATABASE_FILENAME
        )
        if not 0 < busy_timeout <= 60:
            raise ValueError("SQLite busy_timeout must be greater than zero and at most 60 seconds")
        self.busy_timeout = busy_timeout
        self._failpoint = failpoint
        self._runtime_only = runtime_only

    def exists(self) -> bool:
        # A malformed or partial target must be inspected, never replaced.
        return self.database_path.exists()

    @staticmethod
    def runtime_snapshot(full: BackendSnapshot) -> BackendSnapshot:
        """Reuse the validated startup projection without retaining archived data."""
        stores = {name: store for name, store in full.stores.items() if name not in ARCHIVE_TABLES}
        cache = stores[ZABBIX_ALERTS_STORE]
        alerts = {ZABBIX_ALERTS_KEY: cache.data[ZABBIX_ALERTS_KEY]} if ZABBIX_ALERTS_KEY in cache.data else {}
        stores[cache.name] = StoreSnapshot(cache.name, cache.revision, alerts)
        return BackendSnapshot(full.revision, full.transaction_id, stores, full.migration)

    def inspect(self) -> BackendSnapshot:
        """Check all stores without recovering a hot journal."""
        return self._read_snapshot(read_only=True)

    def snapshot(self, previous: BackendSnapshot | None = None) -> BackendSnapshot:
        return self._read_snapshot(read_only=False, previous=previous)

    def _read_snapshot(self, *, read_only: bool, previous: BackendSnapshot | None = None) -> BackendSnapshot:
        with contextlib.closing(self.connect(read_only=read_only)) as connection:
            connection.execute("BEGIN")
            try:
                result = self._load(connection, runtime_only=self._runtime_only and not read_only, previous=previous)
            finally:
                connection.rollback()
            return result

    def bootstrap(
        self,
        *,
        stores: Mapping[str, Any] | None = None,
        migration: dict[str, Any] | None = None,
        transaction_id: str | None = None,
    ) -> BackendSnapshot:
        """Publish a complete new database once; leave existing targets alone."""

        initial = default_store_data() if stores is None else copy.deepcopy(dict(stores))
        if set(initial) != set(STORE_SPECS):
            raise SchemaError("initial store set mismatch")
        for name, data in initial.items():
            validate_store_data(name, 1, data)
        if migration is not None and not isinstance(migration, dict):
            raise SchemaError("migration must be an object or null")
        try:
            migration_json = json.dumps(migration, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise SchemaError("migration contains a non-JSON value") from exc
        tx_id = transaction_id or uuid.uuid4().hex
        if not isinstance(tx_id, str) or not tx_id.strip():
            raise SchemaError("transaction_id must be a non-empty string")
        with StateLock(self.data_root):
            if self.exists():
                raise StorageConflictError(f"SQLite database already exists: {self.database_path}")
            secure_directory(self.database_path.parent)
            descriptor, raw_path = tempfile.mkstemp(prefix=".sqlite-bootstrap-", dir=self.database_path.parent)
            os.close(descriptor)
            temporary = Path(raw_path)
            try:
                with contextlib.closing(self._connect_path(temporary, mode="rw")) as connection:
                    connection.execute("PRAGMA journal_mode=DELETE")
                    connection.execute("BEGIN IMMEDIATE")
                    try:
                        create_schema(connection)
                        connection.execute(
                            "INSERT INTO storage_metadata VALUES (1, ?, 1, ?, ?)",
                            (SCHEMA_VERSION, tx_id, migration_json),
                        )
                        for name, data in initial.items():
                            next_id = data["next_id"] if name in INDEXED_STORES else None
                            connection.execute("INSERT INTO store_revisions VALUES (?, 1, ?)", (name, next_id))
                            write_store(connection, name, data)
                        self._load(connection)
                        connection.commit()
                    except BaseException:
                        connection.rollback()
                        raise
                tighten_file_permissions(temporary)
                with temporary.open("rb+") as handle:
                    os.fsync(handle.fileno())
                os.replace(temporary, self.database_path)
                fsync_directory(self.database_path.parent)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    temporary.unlink()
                with contextlib.suppress(FileNotFoundError):
                    Path(str(temporary) + "-journal").unlink()
            return self.snapshot()

    def commit(
        self, *, base_revision: int, changes: Mapping[str, Any], previous: BackendSnapshot | None = None
    ) -> BackendSnapshot:
        unknown = sorted(set(changes) - set(STORE_SPECS))
        if unknown:
            raise SchemaError(f"unknown stores in commit: {unknown}")
        if self._runtime_only and changes.keys() & ARCHIVE_TABLES.keys():
            raise SchemaError("archived monitoring stores are read-only")
        # Validate the whole mutation before acquiring the SQL writer lock.
        for name, data in changes.items():
            if isinstance(data, (StorePatch, AuditAppend)):
                data.validate(name)
            else:
                validate_store_data(name, 1, data)
        with contextlib.closing(self.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE" if changes else "BEGIN")
            try:
                current = self._load(connection, runtime_only=self._runtime_only, previous=previous)
                if current.revision != base_revision:
                    raise StorageConflictError(
                        f"stale storage revision {base_revision}; current revision is {current.revision}"
                    )
                effective: dict[str, Any] = {}
                for name, change in changes.items():
                    prior = current.stores[name].data
                    data = change.merge(name, prior) if isinstance(change, (StorePatch, AuditAppend)) else change
                    if data != prior:
                        effective[name] = data
                if not effective:
                    connection.rollback()
                    return current
                tx_id = uuid.uuid4().hex
                for name, data in effective.items():
                    change = changes[name]
                    if isinstance(change, (StorePatch, AuditAppend)):
                        write_patch(connection, name, change, current.stores[name].data)
                    elif self._runtime_only and name == ZABBIX_ALERTS_STORE:
                        write_zabbix_alerts(connection, data)
                    else:
                        write_store(connection, name, data)
                    next_id = data["next_id"] if name in INDEXED_STORES else None
                    connection.execute(
                        "UPDATE store_revisions SET revision=revision+1, next_id=? WHERE store_name=?", (next_id, name)
                    )
                    self._checkpoint(f"after_store:{name}")
                connection.execute(
                    "UPDATE storage_metadata SET revision=revision+1, transaction_id=? WHERE singleton=1", (tx_id,)
                )
                if self._runtime_only:
                    # An exact revision match in this transaction makes unchanged
                    # rows reusable. The new projections were detached and validated.
                    stores = dict(current.stores)
                    for name, data in effective.items():
                        stores[name] = StoreSnapshot(name, stores[name].revision + 1, data)
                    result = BackendSnapshot(current.revision + 1, tx_id, stores, current.migration)
                else:
                    result = self._load(connection)
                self._checkpoint("before_commit")
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
            try:
                self._checkpoint("after_commit")
            except BaseException as exc:
                raise CommittedTransactionError(result) from exc
            return result

    def backup(self, label: Literal["remnawave", "outbox"]) -> Path:
        """Publish a verified, durable snapshot before a runtime schema change."""
        directory = self.data_root / "sqlite-backups"
        secure_directory(directory)
        target = directory / f"{label}-{int(time.time())}-{uuid.uuid4().hex}.sqlite3"
        fd, name = tempfile.mkstemp(prefix=f".{label}-", dir=directory)
        os.close(fd)
        temporary = Path(name)
        try:
            with (
                contextlib.closing(self.connect(read_only=True)) as source,
                contextlib.closing(sqlite3.connect(temporary)) as destination,
            ):
                source.backup(destination)
                if destination.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise SchemaError("Не удалось проверить резервную копию SQLite")
            tighten_file_permissions(temporary)
            with temporary.open("rb+") as file:
                os.fsync(file.fileno())
            os.replace(temporary, target)
            fsync_directory(directory)
            return target
        finally:
            temporary.unlink(missing_ok=True)

    def install_delivery_index(self) -> None:
        with contextlib.closing(self.connect(read_only=True)) as db:
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name='outbox_incomplete_event_idx'"
            ).fetchone():
                return
        self.backup("outbox")
        with contextlib.closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(ACTIVE_RECIPIENT_INDEX)

    def unit_of_work(self, previous: BackendSnapshot | None = None) -> UnitOfWork:
        return UnitOfWork(self, previous)

    def connect(self, *, read_only: bool = False) -> sqlite3.Connection:
        if not self.database_path.is_file():
            raise StorageConflictError(f"SQLite database does not exist: {self.database_path}")
        return self._connect_path(self.database_path, mode="ro" if read_only else "rw")

    def _connect_path(self, path: Path, *, mode: str) -> sqlite3.Connection:
        connection = sqlite3.connect(
            f"{path.as_uri()}?mode={mode}", uri=True, timeout=self.busy_timeout, isolation_level=None
        )
        try:
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA synchronous=EXTRA")
            if mode == "ro":
                connection.execute("PRAGMA query_only=ON")
        except BaseException:
            connection.close()
            raise
        return connection

    def _load(
        self, connection: sqlite3.Connection, *, runtime_only: bool = False, previous: BackendSnapshot | None = None
    ) -> BackendSnapshot:
        try:
            row = connection.execute(
                "SELECT schema_version, revision, transaction_id, migration FROM storage_metadata WHERE singleton=1"
            ).fetchone()
            if row is None or row[0] != SCHEMA_VERSION:
                raise SchemaError("unsupported or incomplete SQLite storage schema")
            _, revision, tx_id, raw_migration = row
            if not isinstance(revision, int) or revision < 1 or not isinstance(tx_id, str) or not tx_id:
                raise SchemaError("invalid SQLite storage metadata")
            migration = decode_json(raw_migration, source="SQLite migration") if raw_migration else None
            if migration is not None and not isinstance(migration, dict):
                raise SchemaError("SQLite migration must be an object or null")
            versions = dict(
                (name, (version, next_id))
                for name, version, next_id in connection.execute(
                    "SELECT store_name, revision, next_id FROM store_revisions"
                )
            )
            if set(versions) != set(STORE_SPECS):
                raise SchemaError("SQLite store set mismatch")
            stores = {}
            for name, (version, next_id) in versions.items():
                if not isinstance(version, int) or version < 1 or version > revision:
                    raise SchemaError(f"invalid SQLite store revision: {name}")
                if runtime_only and name in ARCHIVE_TABLES:
                    continue
                # Only a snapshot from this same runtime may be reused. Bootstrap,
                # migration and read-only inspection always validate all v1 data.
                prior = previous.stores.get(name) if previous and runtime_only else None
                if prior is not None and prior.revision == version:
                    stores[name] = prior
                    continue
                if runtime_only and name == ZABBIX_ALERTS_STORE:
                    data = read_zabbix_alerts(connection)
                else:
                    data = read_store(connection, name, next_id)
                validate_store_data(name, version, data)
                stores[name] = StoreSnapshot(name, version, data)
            return BackendSnapshot(revision, tx_id, stores, migration)
        except sqlite3.DatabaseError as exc:
            raise SchemaError(f"invalid SQLite database: {exc}") from exc

    def _checkpoint(self, name: str) -> None:
        if self._failpoint is not None:
            self._failpoint(name)


__all__ = ["DATABASE_FILENAME", "SQLiteBackend"]
