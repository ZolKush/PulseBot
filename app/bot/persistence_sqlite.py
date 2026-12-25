"""Row-based PTB state in the application database, using PTB's bot-aware codec."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json

# Trusted local state uses PTB's pinned bot-aware codec.
import pickle  # nosec B403
import sqlite3
import threading
from pathlib import Path
from typing import Any

from telegram.ext import BasePersistence
from telegram.ext._picklepersistence import _BotPickler, _BotUnpickler

from ..persistence.workers import await_completion, run_worker

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS telegram_data ("
    "kind TEXT NOT NULL, entity_key TEXT NOT NULL, payload BLOB NOT NULL, "
    "PRIMARY KEY (kind, entity_key))",
    "CREATE TABLE IF NOT EXISTS telegram_conversations ("
    "handler TEXT NOT NULL, conversation_key TEXT NOT NULL, payload BLOB NOT NULL, "
    "PRIMARY KEY (handler, conversation_key))",
    "CREATE TABLE IF NOT EXISTS telegram_migrations (name TEXT PRIMARY KEY)",
)
_UPSERT_DATA = (
    "INSERT INTO telegram_data(kind, entity_key, payload) VALUES (?, ?, ?) "
    "ON CONFLICT(kind, entity_key) DO UPDATE SET payload=excluded.payload "
    "WHERE telegram_data.payload != excluded.payload"
)
_UPSERT_CONVERSATION = (
    "INSERT INTO telegram_conversations(handler, conversation_key, payload) VALUES (?, ?, ?) "
    "ON CONFLICT(handler, conversation_key) DO UPDATE SET payload=excluded.payload "
    "WHERE telegram_conversations.payload != excluded.payload"
)
_DELETE_DATA = "DELETE FROM telegram_data WHERE kind=? AND entity_key=?"
_DELETE_CONVERSATION = "DELETE FROM telegram_conversations WHERE handler=? AND conversation_key=?"
_BATCH_SIZE = 100
_DELETE = object()
_Change = tuple[str, str, str, object]


class SQLitePersistence(BasePersistence[dict, dict, dict]):
    """Persist each user/chat/conversation separately, without a mutable file cache.

    The pinned PTB codec preserves tuples, datetimes, Telegram objects and bot
    placeholders. Database contents, like the previous pickle, must be trusted.
    Schema creation occurs on first use, never merely on import or construction.
    """

    def __init__(self, database_path: str | Path, *, update_interval: float = 60) -> None:
        super().__init__(update_interval=update_interval)
        self.database_path = Path(database_path)
        self._schema_lock = threading.Lock()
        self._schema_ready = False
        self._writer = asyncio.Lock()
        self._pending: tuple[list[_Change], asyncio.Task[None]] | None = None
        self._batches: set[asyncio.Task[None]] = set()

    def _connect(self) -> sqlite3.Connection:
        # Startup reads can run on different workers. Publish readiness only after
        # creating all tables so another call can retry failed initialization.
        with self._schema_lock:
            if not self._schema_ready:
                self.database_path.parent.mkdir(parents=True, exist_ok=True)
                connection = self._open()
                try:
                    with connection:
                        connection.execute("BEGIN IMMEDIATE")
                        for statement in _SCHEMA:
                            connection.execute(statement)
                    with contextlib.suppress(OSError):
                        self.database_path.chmod(0o600)
                    self._schema_ready = True
                    return connection
                except BaseException:
                    connection.close()
                    raise
        return self._open()

    def _open(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=5)
        try:
            connection.execute("PRAGMA synchronous=EXTRA")
            connection.execute("PRAGMA foreign_keys=ON")
            return connection
        except BaseException:
            connection.close()
            raise

    def _encode(self, value: object) -> bytes:
        stream = io.BytesIO()
        _BotPickler(self.bot, stream, protocol=pickle.HIGHEST_PROTOCOL).dump(value)
        return stream.getvalue()

    def _decode(self, payload: bytes) -> Any:
        # PTB's serializer is required to restore the current bot into objects.
        return _BotUnpickler(self.bot, io.BytesIO(payload)).load()

    def _read_data(self, kind: str) -> dict[str, Any]:
        with contextlib.closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT entity_key, payload FROM telegram_data WHERE kind = ?", (kind,)
            ).fetchall()
        return {key: self._decode(payload) for key, payload in rows}

    def _read_conversations(self, name: str) -> dict[tuple, object]:
        with contextlib.closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT conversation_key, payload FROM telegram_conversations WHERE handler=?", (name,)
            ).fetchall()
        return {tuple(json.loads(key)): self._decode(payload) for key, payload in rows}

    def _commit_batch(self, changes: list[_Change]) -> None:
        # Serialize PTB's private snapshots before taking the shared SQLite write lock.
        commands = [
            (sql, (kind, key) if data is _DELETE else (kind, key, self._encode(data)))
            for sql, kind, key, data in changes
        ]
        with contextlib.closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            for sql, parameters in commands:
                connection.execute(sql, parameters)

    async def _write_batch(self, changes: list[_Change]) -> None:
        # Allow sibling updates to join even with an eager asyncio task factory.
        await asyncio.sleep(0)
        async with self._writer:
            if self._pending is not None and self._pending[0] is changes:
                self._pending = None
            await run_worker(self._commit_batch, changes)

    async def _enqueue(self, sql: str, kind: str, key: str, data: object = _DELETE) -> None:
        # PTB gathers writes concurrently. Join a batch until its worker starts,
        # then wait for the same commit (or rollback) as every other caller.
        change = (sql, kind, key, data)
        if self._pending is None or len(self._pending[0]) >= _BATCH_SIZE:
            changes = [change]
            task = asyncio.create_task(self._write_batch(changes))
            self._batches.add(task)
            task.add_done_callback(self._batches.discard)
            self._pending = changes, task
        else:
            changes, task = self._pending
            changes.append(change)
        await await_completion(task)

    async def get_user_data(self) -> dict[int, dict]:
        return {int(key): value for key, value in (await run_worker(self._read_data, "user")).items()}

    async def get_chat_data(self) -> dict[int, dict]:
        return {int(key): value for key, value in (await run_worker(self._read_data, "chat")).items()}

    async def get_bot_data(self) -> dict:
        return (await run_worker(self._read_data, "bot")).get("0", {})

    async def get_callback_data(self) -> Any:
        return (await run_worker(self._read_data, "callback")).get("0")

    async def get_conversations(self, name: str) -> dict[tuple, object]:
        return await run_worker(self._read_conversations, name)

    async def update_user_data(self, user_id: int, data: dict) -> None:
        await self._enqueue(_UPSERT_DATA, "user", str(user_id), data)

    async def update_chat_data(self, chat_id: int, data: dict) -> None:
        await self._enqueue(_UPSERT_DATA, "chat", str(chat_id), data)

    async def update_bot_data(self, data: dict) -> None:
        await self._enqueue(_UPSERT_DATA, "bot", "0", data)

    async def update_callback_data(self, data: Any) -> None:
        await self._enqueue(_UPSERT_DATA, "callback", "0", data)

    async def update_conversation(self, name: str, key: tuple, new_state: object | None) -> None:
        encoded_key = json.dumps(key, separators=(",", ":"), ensure_ascii=True)
        if new_state is None:
            await self._enqueue(_DELETE_CONVERSATION, name, encoded_key)
        else:
            await self._enqueue(_UPSERT_CONVERSATION, name, encoded_key, new_state)

    async def drop_user_data(self, user_id: int) -> None:
        await self._enqueue(_DELETE_DATA, "user", str(user_id))

    async def drop_chat_data(self, chat_id: int) -> None:
        await self._enqueue(_DELETE_DATA, "chat", str(chat_id))

    async def refresh_user_data(self, user_id: int, user_data: dict) -> None:
        """A single bot process owns the in-memory PTB context between updates."""
        del user_id, user_data

    async def refresh_chat_data(self, chat_id: int, chat_data: dict) -> None:
        """A single bot process owns the in-memory PTB context between updates."""
        del chat_id, chat_data

    async def refresh_bot_data(self, bot_data: dict) -> None:
        """A single bot process owns the in-memory PTB context between updates."""
        del bot_data

    async def flush(self) -> None:
        """Drain all submitted work, including any batches queued behind a failure."""
        if self._batches:
            results = await await_completion(asyncio.gather(*self._batches, return_exceptions=True))
            for result in results:
                if isinstance(result, BaseException):
                    raise result


def build_sqlite_persistence(database_path: str | Path) -> SQLitePersistence:
    return SQLitePersistence(database_path)


__all__ = ["SQLitePersistence", "build_sqlite_persistence"]
