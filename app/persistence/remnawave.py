"""Additive RemnaWave schema, replay inbox and technical audit in the main SQLite file."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sqlite3
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from .errors import SchemaError
from .io import fsync_directory, secure_directory, tighten_file_permissions
from .sqlite_backend import SQLiteBackend

T = TypeVar("T")
JOURNAL_RETENTION = 30 * 24 * 3600
REPLAY_RETENTION = 600

_SCHEMA = (
    "CREATE UNIQUE INDEX IF NOT EXISTS subscription_remnawave_id_idx "
    "ON subscription_accounts(json_extract(payload, '$.remnawave_id')) "
    "WHERE json_extract(payload, '$.remnawave_id') IS NOT NULL",
    "CREATE TABLE IF NOT EXISTS remnawave_control (key TEXT PRIMARY KEY, value INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS remnawave_journal (created_at INTEGER NOT NULL, event TEXT NOT NULL, amount INTEGER)",
    "CREATE INDEX IF NOT EXISTS remnawave_journal_age_idx ON remnawave_journal(created_at)",
    "CREATE TABLE IF NOT EXISTS remnawave_inbox (position INTEGER PRIMARY KEY AUTOINCREMENT, "
    "digest BLOB NOT NULL UNIQUE, received_at INTEGER NOT NULL, "
    "user_id INTEGER NOT NULL, pending INTEGER NOT NULL DEFAULT 1)",
    "CREATE INDEX IF NOT EXISTS remnawave_inbox_pending_idx ON remnawave_inbox(pending, user_id)",
    "CREATE INDEX IF NOT EXISTS remnawave_inbox_age_idx ON remnawave_inbox(received_at)",
)

_RESERVED_NAME_INDEX = "subscription_remnawave_reserved_username_idx"
_RESERVED_NAME_EXPR = "json_extract(payload, '$.remnawave_reserved_username')"
_USERNAME_MIGRATION = (
    f"CREATE UNIQUE INDEX IF NOT EXISTS {_RESERVED_NAME_INDEX} "
    f"ON subscription_accounts({_RESERVED_NAME_EXPR} COLLATE NOCASE) "
    f"WHERE {_RESERVED_NAME_EXPR} IS NOT NULL"
)


class RemnaWaveStore:
    def __init__(self, path: Path | str) -> None:
        self.backend = SQLiteBackend(path)

    @staticmethod
    def _installed(db: sqlite3.Connection) -> bool:
        return bool(
            db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='remnawave_control'").fetchone()
        )

    async def _run(self, fn: Callable[[sqlite3.Connection], T], *, write: bool = True) -> T:
        def run() -> T:
            with contextlib.closing(self.backend.connect(read_only=not write)) as db, db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                return fn(db)

        return await self._thread(run)

    @staticmethod
    async def _thread(fn: Callable[[], T]) -> T:
        task = asyncio.create_task(asyncio.to_thread(fn))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.shield(task)
            task.result()
            raise

    async def install(self, *, backup: bool = True) -> None:
        def current(db: sqlite3.Connection) -> bool:
            return (
                self._installed(db)
                and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (_RESERVED_NAME_INDEX,)
                ).fetchone()
                is not None
            )

        if await self._run(current, write=False):
            return
        if backup:
            await self.backup()

        def install(db: sqlite3.Connection) -> None:
            invalid = db.execute(
                "SELECT 1 FROM subscription_accounts WHERE "
                "record_key IS NULL OR CAST(record_key AS INTEGER) <= 0 OR "
                "CAST(CAST(record_key AS INTEGER) AS TEXT) != record_key OR "
                "(json_extract(payload, '$.remnawave_id') IS NOT NULL AND "
                "(json_type(payload, '$.remnawave_id') != 'integer' "
                "OR json_extract(payload, '$.remnawave_id') NOT BETWEEN 1 AND 9007199254740991)) LIMIT 1"
            ).fetchone()
            duplicated = db.execute(
                "SELECT 1 FROM subscription_accounts "
                "WHERE json_extract(payload, '$.remnawave_id') IS NOT NULL "
                "GROUP BY json_extract(payload, '$.remnawave_id') HAVING COUNT(*) > 1 LIMIT 1"
            ).fetchone()
            if invalid or duplicated:
                raise SchemaError("Некорректные или повторяющиеся привязки RemnaWave в SQLite")
            for statement in _SCHEMA:
                db.execute(statement)
            db.execute(_USERNAME_MIGRATION)

        await self._run(install)

    async def backup(self) -> Path:
        """Publish a consistent, checked SQLite snapshot including committed journal state."""

        def create() -> Path:
            directory = self.backend.data_root / "sqlite-backups"
            secure_directory(directory)
            target = directory / f"remnawave-{int(time.time())}-{uuid.uuid4().hex}.sqlite3"
            fd, name = tempfile.mkstemp(prefix=".remnawave-", dir=directory)
            os.close(fd)
            temporary = Path(name)
            try:
                with (
                    contextlib.closing(self.backend.connect(read_only=True)) as source,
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

        return await self._thread(create)

    async def read_control(self) -> dict[str, int]:
        def read(db: sqlite3.Connection) -> dict[str, int]:
            return dict(db.execute("SELECT key, value FROM remnawave_control")) if self._installed(db) else {}

        return await self._run(read, write=False)

    async def record(self, event: str, *, amount: int | None = None, **control: int) -> None:
        now = int(time.time())

        def write(db: sqlite3.Connection) -> None:
            db.executemany(
                "INSERT INTO remnawave_control VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                control.items(),
            )
            db.execute("INSERT INTO remnawave_journal VALUES(?, ?, ?)", (now, event, amount))
            self._prune(db, now)

        await self._run(write)

    @staticmethod
    def _prune(db: sqlite3.Connection, now: int) -> None:
        db.execute("DELETE FROM remnawave_journal WHERE created_at < ?", (now - JOURNAL_RETENTION,))
        db.execute("DELETE FROM remnawave_inbox WHERE received_at < ?", (now - REPLAY_RETENTION,))

    async def prune(self) -> None:
        await self._run(lambda db: self._prune(db, int(time.time())))

    async def journal(self, offset: int) -> list[tuple[int, str, int | None]]:
        def read(db: sqlite3.Connection) -> list[tuple[int, str, int | None]]:
            if not self._installed(db):
                return []
            return db.execute(
                "SELECT created_at, event, amount FROM remnawave_journal WHERE created_at >= ? "
                "ORDER BY rowid DESC LIMIT 10 OFFSET ?",
                (int(time.time()) - JOURNAL_RETENTION, offset),
            ).fetchall()

        return await self._run(read, write=False)

    async def receive(self, digest: bytes, user_id: int) -> None:
        now = int(time.time())

        def write(db: sqlite3.Connection) -> None:
            db.execute("DELETE FROM remnawave_inbox WHERE received_at < ?", (now - REPLAY_RETENTION,))
            inserted = db.execute(
                "INSERT OR IGNORE INTO remnawave_inbox(digest, received_at, user_id) VALUES(?, ?, ?)",
                (digest, now, user_id),
            ).rowcount
            if inserted:
                db.execute(
                    "INSERT INTO remnawave_control VALUES('last_webhook', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (now,),
                )

        await self._run(write)

    async def inbox(self) -> list[tuple[int, int]]:
        def read(db: sqlite3.Connection) -> list[tuple[int, int]]:
            return db.execute(
                "SELECT user_id, MAX(rowid) FROM remnawave_inbox WHERE pending=1 AND received_at >= ? "
                "GROUP BY user_id ORDER BY MIN(rowid) LIMIT 12",
                (int(time.time()) - REPLAY_RETENTION,),
            ).fetchall()

        return await self._run(read, write=False)

    async def mark_webhooks_handled(self, user_id: int, last_row: int) -> None:
        def finish(db: sqlite3.Connection) -> None:
            db.execute(
                "UPDATE remnawave_inbox SET pending=0 WHERE user_id=? AND rowid<=? AND pending=1",
                (user_id, last_row),
            )

        await self._run(finish)
