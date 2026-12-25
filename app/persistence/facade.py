"""Stateful application façade backed by transactional SQLite repositories."""

from __future__ import annotations

import asyncio
import copy
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

from ..runtime.logging import logger
from ..users.staff import staff_public_signature
from . import deliveries
from .aggregate_mapping import (
    apply_important_data,
    apply_user_data,
    important_data_from_uow,
    user_data_from_uow,
)
from .aggregates import ImportantData, UpdateAborted, UserData
from .captcha import CaptchaResult, CaptchaStatus, CaptchaStore
from .errors import PersistenceError
from .normalization import normalize_outbox
from .snapshots import BackendSnapshot
from .sqlite_backend import SQLiteBackend
from .unit_of_work import UnitOfWork
from .workers import run_worker

T = TypeVar("T")
A = TypeVar("A", UserData, ImportantData)


class StorageNotInitializedError(PersistenceError):
    """Storage was used before explicit post-lock initialization."""


class StorageFacade:
    def __init__(self) -> None:
        self._backend: SQLiteBackend | None = None
        self._captcha: CaptchaStore | None = None
        self._user = UserData()
        self._important = ImportantData()
        self._revision = 0
        self._snapshot: BackendSnapshot | None = None
        self._update_lock: asyncio.Lock | None = None
        self._publish_lock = threading.RLock()

    def initialize(self, data_dir: Path | str, *, create: bool = False, captcha_enabled: bool | None = None) -> int:
        backend = SQLiteBackend(data_dir)
        if create and not backend.exists():
            from .bootstrap import initialize_empty_layout

            initialize_empty_layout(data_dir)
        with backend.unit_of_work() as uow:
            user = user_data_from_uow(uow)
            important = important_data_from_uow(uow)
            revision = uow.current_snapshot.revision
        # Startup validates all v1 records. Subsequent updates only need the live stores.
        runtime = SQLiteBackend(backend.data_root, runtime_only=True)
        captcha = None
        if captcha_enabled is not None:
            store = CaptchaStore(runtime.connect)
            store.initialize(user.authorized_users.keys(), enabled=captcha_enabled)
            if captcha_enabled:
                captcha = store
        with self._publish_lock:
            self._captcha = captcha
            self._backend = runtime
            self._user = user
            self._important = important
            self._revision = revision
            self._snapshot = None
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
        return await self._update(lambda: self._user, update_fn, user_data_from_uow, apply_user_data)

    async def update_important_data(self, update_fn: Callable[[ImportantData], T]) -> T:
        return await self._update(lambda: self._important, update_fn, important_data_from_uow, apply_important_data)

    async def _update(
        self,
        current: Callable[[], A],
        update_fn: Callable[[A], T],
        load: Callable[[UnitOfWork], A],
        apply: Callable[[UnitOfWork, A, A], None],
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
                    aggregate = copy.deepcopy(previous)
                    result = update_fn(aggregate)
                    if aggregate == previous:
                        self._snapshot = snapshot
                        return result
                    apply(uow, aggregate, previous)
                    try:
                        await uow.commit_async()
                    finally:
                        # A cancelled caller still publishes the committed result.
                        if uow.current_snapshot.revision != snapshot.revision:
                            published = load(uow)
                            with self._publish_lock:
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
                logger.exception("Не удалось обновить SQLite %s", load.__name__)
                raise

    def user_meta(self, user_id: int) -> dict[str, Any] | None:
        with self._publish_lock:
            meta = self._user.authorized_users.get(str(user_id))
            return copy.deepcopy(meta) if isinstance(meta, dict) else None

    def authorized_users(
        self, *, fields: tuple[str, ...] | None = None, remote_id: int | None = None
    ) -> dict[str, dict[str, Any]]:
        with self._publish_lock:
            return copy.deepcopy(
                {
                    k: meta if fields is None else {field: meta.get(field) for field in fields}
                    for k, meta in self._user.authorized_users.items()
                    if remote_id is None or meta.get("remnawave_id") == remote_id
                }
            )

    def service_request(self, request_id: int | str) -> dict[str, Any] | None:
        with self._publish_lock:
            return copy.deepcopy(self._user.service_requests.get(str(request_id)))

    def service_requests(self, *, user_id: int | None = None, status: str | None = None) -> dict[str, dict[str, Any]]:
        with self._publish_lock:
            return copy.deepcopy(
                {
                    k: row
                    for k, row in self._user.service_requests.items()
                    if (user_id is None or row.get("user_id") == user_id)
                    and (status is None or row.get("status") == status)
                }
            )

    def product_settings(self) -> dict[str, Any]:
        with self._publish_lock:
            return copy.deepcopy(self._user.product_settings)

    def user_audit_entries(self, user_id: int, *, limit: int = 5) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        with self._publish_lock:
            for item in reversed(self._user.audit_log):
                try:
                    target = int(item.get("target_user_id", 0) or 0)
                except (TypeError, ValueError):
                    continue
                if target == int(user_id):
                    result.append(copy.deepcopy(item))
                    if len(result) >= max(1, int(limit)):
                        break
        return result

    def active_maintenance(self) -> dict[str, Any] | None:
        with self._publish_lock:
            item = self._important.maintenance
            return copy.deepcopy(item) if item.get("active") else None

    def scheduled_maintenance(self) -> dict[str, Any] | None:
        with self._publish_lock:
            item = self._important.scheduled_maintenance
            return copy.deepcopy(item) if item.get("id") else None

    def ticket(self, ticket_id: int) -> dict[str, Any] | None:
        with self._publish_lock:
            item = self._important.tickets.get(str(ticket_id))
            return copy.deepcopy(item) if isinstance(item, dict) else None

    def ticket_summaries(self) -> dict[str, dict[str, Any]]:
        with self._publish_lock:
            return {
                key: copy.deepcopy({field: item for field, item in value.items() if field != "messages"})
                for key, value in self._important.tickets.items()
                if isinstance(value, dict)
            }

    def ticket_creations(self) -> list[tuple[object, object]]:
        """Snapshot quota inputs without copying ticket conversations or attachments."""
        with self._publish_lock:
            return [
                (ticket.get("user_id"), ticket.get("created_at"))
                for ticket in self._important.tickets.values()
                if isinstance(ticket, dict)
            ]

    def user_open_tickets(self, user_id: int) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        with self._publish_lock:
            for ticket in self._important.tickets.values():
                if not isinstance(ticket, dict):
                    continue
                try:
                    owner_id = int(ticket.get("user_id", 0) or 0)
                except (TypeError, ValueError):
                    continue
                if owner_id == user_id and str(ticket.get("status", "open")) != "closed":
                    result.append(copy.deepcopy(ticket))
        return result

    def admin_name(self, admin_id: int) -> str | None:
        meta = self.user_meta(admin_id)
        if (
            not isinstance(meta, dict)
            or meta.get("role") != "admin"
            or meta.get("access_state") != "approved"
            or not bool(meta.get("enabled"))
        ):
            return None
        return staff_public_signature(meta)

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
                removed = deliveries.save(backend, self._revision, source, event_id, uid, updated)
                with self._publish_lock:
                    if removed:
                        del aggregate.outbox[event_id]
                    else:
                        event["recipients"][str(uid)] = updated
                    self._revision += 1

            await run_worker(commit)
            return True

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
            self._revision = uow.current_snapshot.revision


__all__ = ["StorageFacade", "StorageNotInitializedError"]
