"""Stateful application façade backed by transactional SQLite repositories."""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

from ..runtime.logging import logger
from . import deliveries
from .aggregate_mapping import (
    Projection,
    apply_important_data,
    apply_user_data,
    important_data_from_uow,
    user_data_from_uow,
)
from .aggregates import ImportantData, UpdateAborted, UserData
from .captcha import CaptchaResult, CaptchaStatus, CaptchaStore
from .drafts import draft
from .errors import PersistenceError
from .indexes import Indexes, Target, pending_point
from .normalization import normalize_outbox
from .queries import StorageQueries
from .snapshots import BackendSnapshot, StoreSnapshot
from .sqlite_backend import SQLiteBackend
from .unit_of_work import UnitOfWork
from .workers import run_worker

T = TypeVar("T")
A = TypeVar("A", UserData, ImportantData)


class StorageNotInitializedError(PersistenceError):
    """Storage was used before explicit post-lock initialization."""


class StorageFacade(StorageQueries):
    def __init__(self) -> None:
        super().__init__()
        self._backend: SQLiteBackend | None = None
        self._captcha: CaptchaStore | None = None
        self._revision = 0
        self._snapshot: BackendSnapshot | None = None
        self._update_lock: asyncio.Lock | None = None

    def initialize(self, data_dir: Path | str, *, create: bool = False, captcha_enabled: bool | None = None) -> int:
        backend = SQLiteBackend(data_dir)
        if create and not backend.exists():
            from .bootstrap import initialize_empty_layout

            initialize_empty_layout(data_dir)
        with backend.unit_of_work() as uow:
            user = user_data_from_uow(uow)
            important = important_data_from_uow(uow)
            snapshot = SQLiteBackend.runtime_snapshot(uow.current_snapshot)
            revision = snapshot.revision
        # Startup validates all v1 records. Subsequent updates only need the live stores.
        runtime = SQLiteBackend(backend.data_root, runtime_only=True)
        captcha = None
        if captcha_enabled is not None:
            # Only the launcher installs runtime indexes. Inspection stays read-only.
            runtime.install_delivery_index()
            store = CaptchaStore(runtime.connect)
            store.initialize(user.authorized_users.keys(), enabled=captcha_enabled)
            if captcha_enabled:
                captcha = store
        with self._publish_lock:
            self._captcha = captcha
            self._backend = runtime
            self._user = user
            self._important = important
            self._indexes = Indexes(user, important)
            self._revision = revision
            self._snapshot = snapshot
            self._update_lock = None
        return revision

    def captcha(self) -> CaptchaStore:
        if self._captcha is None:
            raise StorageNotInitializedError("CAPTCHA storage is inactive")
        return self._captcha

    def _captcha_reader(self) -> CaptchaStore:
        backend = self._require_backend()
        return CaptchaStore(lambda: backend.connect(read_only=True))

    async def captcha_status(self, user_id: int) -> CaptchaStatus:
        return await self._captcha_reader().status(user_id)

    async def captcha_passes(self) -> dict[int, CaptchaResult]:
        return await self._captcha_reader().passes()

    async def update_user_data(self, update_fn: Callable[[UserData], T]) -> T:
        return await self._update(lambda: self._user, update_fn, apply_user_data)

    async def update_important_data(self, update_fn: Callable[[ImportantData], T]) -> T:
        return await self._update(lambda: self._important, update_fn, apply_important_data)

    async def _update(
        self,
        current: Callable[[], A],
        update_fn: Callable[[A], T],
        apply: Callable[[BackendSnapshot, A, A], Projection[A]],
    ) -> T:
        backend = self._require_backend()
        async with self._lock():
            try:
                async with backend.unit_of_work(self._snapshot) as uow:
                    snapshot = uow.current_snapshot
                    if snapshot.revision != self._revision:
                        # An offline writer advanced the database. Refresh both sides
                        # before the callback makes permission or cross-store checks.
                        self._reload(uow)
                    previous = current()
                    aggregate = draft(previous)
                    result = update_fn(aggregate)
                    publication = apply(snapshot, aggregate, previous)
                    if not publication.stores:
                        self._snapshot = snapshot
                        return result
                    try:
                        await uow.commit_async(publication.stores)
                    finally:
                        # A cancelled caller still publishes the committed result.
                        if uow.current_snapshot.revision != snapshot.revision:
                            published = publication.value
                            with self._publish_lock:
                                self._indexes.publish(previous, published, publication.keys)
                                if isinstance(published, UserData):
                                    self._user = published
                                else:
                                    self._important = published
                                self._revision = uow.current_snapshot.revision
                        self._snapshot = uow.current_snapshot
                    return result
            except UpdateAborted:
                raise
            except Exception:
                logger.exception("Не удалось обновить SQLite %s", apply.__name__)
                raise

    async def update_review_message(
        self, admin_id: int, chat_id: int, message_id: int, callback: Callable[[UserData, frozenset[Target]], int]
    ) -> int:
        # Wait for any in-flight registration before a negative lookup. Recheck
        # under the transaction lock on a hit (another writer may have won).
        async with self._lock():
            if not self.review_message_targets(admin_id, chat_id, message_id):
                return 0
        return await self.update_user_data(
            lambda data: callback(data, self.review_message_targets(admin_id, chat_id, message_id))
        )

    async def due_outbox(self, limit: int) -> list[tuple[str, str, int]]:
        return await run_worker(deliveries.due, self._require_backend(), limit)

    async def retire_outbox(self, obsolete: Callable[[str, dict[str, Any]], bool], limit: int, deadline: float) -> int:
        """Check candidates again under the write lock in case an event was replaced."""
        with self._publish_lock:
            candidates: dict[str, list[str]] = {"user": [], "important": []}
            for source, events in (("user", self._user.outbox), ("important", self._important.outbox)):
                for key, event in events.items():
                    if limit <= 0:
                        break
                    if obsolete(source, event):
                        candidates[source].append(key)
                        limit -= 1

        def retire(aggregate: UserData | ImportantData) -> int:
            source = "user" if isinstance(aggregate, UserData) else "important"
            removed = 0
            for key in candidates[source]:
                event = aggregate.outbox.get(key)
                if event is not None and obsolete(source, event):
                    del aggregate.outbox[key]
                    removed += 1
            return removed

        clock = asyncio.get_running_loop().time
        count = 0
        if candidates["user"] and clock() < deadline:
            count += await self.update_user_data(retire)
        if candidates["important"] and clock() < deadline:
            count += await self.update_important_data(retire)
        return count

    def delivery(self, source: str, event_id: str, uid: int) -> tuple[dict[str, Any], dict[str, Any]] | None:
        with self._publish_lock:
            aggregate = self._user if source == "user" else self._important
            event = aggregate.outbox.get(event_id)
            if not event or (state := event["recipients"].get(str(uid))) is None:
                return None
            return copy.deepcopy({k: v for k, v in event.items() if k != "recipients"}), dict(state)

    async def update_recipient(
        self,
        source: str,
        event_id: str,
        uid: int,
        expected: tuple[dict[str, Any], dict[str, Any]],
        state: dict[str, Any],
    ) -> bool:
        """Serialize receipt writes with domain updates, including cancellation cleanup."""
        backend = self._require_backend()
        async with self._lock():
            aggregate = self._user if source == "user" else self._important
            if self.delivery(source, event_id, uid) != expected:
                return False
            event = aggregate.outbox[event_id]
            updated = dict(state)

            def commit() -> None:
                removed, tx_id = deliveries.save(
                    backend,
                    self._revision,
                    source,
                    event_id,
                    uid,
                    updated,
                    retain=source == "important" and event["kind"] == "incident_open",
                )
                with self._publish_lock:
                    if source == "user" and event["completion"].get("type") == "review_card":
                        for receipt, active in ((expected[1], False), (updated, True)):
                            if point := pending_point(uid, receipt):
                                self._indexes.link(point, ("outbox", event_id), active)
                    self._cache_receipt(tx_id, event_id, uid, updated, removed)
                    if removed:
                        del aggregate.outbox[event_id]
                    else:
                        event["recipients"][str(uid)] = updated
                    self._revision += 1

            await run_worker(commit)
            return True

    def _cache_receipt(self, tx_id: str, key: str, uid: int, state: dict[str, Any], removed: bool) -> None:
        snapshot = self._snapshot
        if not snapshot or snapshot.revision != self._revision:
            return
        store = snapshot.stores["messaging.outbox"]
        events = dict(store.data)
        if removed:
            events.pop(key, None)
        else:
            event = events[key]
            recipients = dict(event["recipients"])
            recipients[str(uid)] = state
            events[key] = {**event, "recipients": recipients}
        stores = dict(snapshot.stores)
        stores[store.name] = StoreSnapshot(store.name, store.revision + 1, events)
        self._snapshot = BackendSnapshot(snapshot.revision + 1, tx_id, stores, snapshot.migration)

    def outbox(self) -> list[tuple[str, dict[str, Any]]]:
        with self._publish_lock:
            events = [
                *[("user", copy.deepcopy(event)) for event in self._user.outbox.values()],
                *[("important", copy.deepcopy(event)) for event in self._important.outbox.values()],
            ]
        events.sort(key=lambda item: str(item[1].get("created_at") or ""))
        return events

    async def mutate_user_meta(
        self,
        user_id: int,
        mutate_fn: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any] | None:
        def apply(aggregate: UserData) -> dict[str, Any]:
            current = aggregate.authorized_users.get(str(user_id))
            if not isinstance(current, dict):
                raise UpdateAborted()
            updated = UserData._normalize_user(mutate_fn(copy.deepcopy(current)))
            updated["user_id"] = int(user_id)
            aggregate.authorized_users[str(user_id)] = updated
            return copy.deepcopy(updated)

        try:
            return await self.update_user_data(apply)
        except UpdateAborted:
            return None

    async def mutate_outbox(
        self,
        source: str,
        event_id: str,
        mutate_fn: Callable[[dict[str, Any]], dict[str, Any] | None],
    ) -> dict[str, Any] | None:
        if source not in {"user", "important"}:
            raise ValueError(f"unknown outbox source: {source}")

        def apply(aggregate: UserData | ImportantData) -> dict[str, Any] | None:
            current = aggregate.outbox.get(event_id)
            if not isinstance(current, dict):
                raise UpdateAborted()
            updated = mutate_fn(copy.deepcopy(current))
            if updated is None:
                aggregate.outbox.pop(event_id, None)
                return None
            clean = normalize_outbox({event_id: updated}).get(event_id)
            if not clean:
                raise ValueError("outbox mutation produced an invalid event")
            aggregate.outbox[event_id] = clean
            return copy.deepcopy(clean)

        try:
            if source == "user":
                return await self.update_user_data(apply)
            return await self.update_important_data(apply)
        except UpdateAborted:
            return None

    def _require_backend(self) -> SQLiteBackend:
        if self._backend is None:
            raise StorageNotInitializedError(
                "SQLite storage is not initialized; call initialize_storage after acquiring the process lock"
            )
        return self._backend

    def _lock(self) -> asyncio.Lock:
        if self._update_lock is None:
            self._update_lock = asyncio.Lock()
        return self._update_lock

    def _reload(self, uow: UnitOfWork) -> None:
        user = user_data_from_uow(uow)
        important = important_data_from_uow(uow)
        with self._publish_lock:
            self._user = user
            self._important = important
            self._indexes = Indexes(user, important)
            self._revision = uow.current_snapshot.revision


__all__ = ["StorageFacade", "StorageNotInitializedError"]
