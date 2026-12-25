"""Repository composition and atomic multi-store commit boundary."""

from __future__ import annotations

from collections.abc import Mapping
from types import TracebackType
from typing import Any, Protocol

from .errors import CommittedTransactionError
from .layout import ZABBIX_ALERTS_STORE
from .repositories import IndexedRepository, ListRepository, MappingRepository
from .snapshots import BackendSnapshot
from .workers import run_worker


class BackendProtocol(Protocol):
    def snapshot(self, previous: BackendSnapshot | None = None) -> BackendSnapshot: ...

    def commit(
        self, *, base_revision: int, changes: Mapping[str, Any], previous: BackendSnapshot | None = None
    ) -> BackendSnapshot: ...


class UnitOfWork:
    """Mutable repository snapshot committed as one durable backend transaction."""

    profiles: MappingRepository
    access: MappingRepository
    subscriptions: MappingRepository
    service_requests: IndexedRepository
    billing_settings: MappingRepository
    help_and_contacts: MappingRepository
    tickets: IndexedRepository
    ticket_messages: MappingRepository
    maintenance: MappingRepository
    outbox: MappingRepository
    audit: ListRepository
    node_status_cache: MappingRepository

    _MAPPING_STORES = {
        "profiles": "users.profiles",
        "access": "access.grants",
        "subscriptions": "subscriptions.accounts",
        "ticket_messages": "support.ticket_messages",
        "outbox": "messaging.outbox",
        "node_status_cache": ZABBIX_ALERTS_STORE,
        "billing_settings": "subscriptions.billing_settings",
        "help_and_contacts": "settings.help_and_contacts",
        "maintenance": "maintenance.state",
    }
    _INDEXED_STORES = {
        "service_requests": "subscriptions.requests",
        "tickets": "support.tickets",
    }

    def __init__(self, backend: BackendProtocol, previous: BackendSnapshot | None = None) -> None:
        self.backend = backend
        self._snapshot = previous
        self._entered = False
        self._committed = False
        self._rolled_back = False
        self._closed = False

    def __enter__(self) -> UnitOfWork:
        if self._entered or self._closed:
            raise RuntimeError("Unit of Work cannot be entered more than once")
        self._open(self.backend.snapshot(self._snapshot))
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        if not self._committed:
            self.rollback()
        self._closed = True

    async def __aenter__(self) -> UnitOfWork:
        if self._entered or self._closed:
            raise RuntimeError("Unit of Work cannot be entered more than once")
        snapshot = await run_worker(self.backend.snapshot, self._snapshot)
        self._open(snapshot)
        return self

    async def __aexit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        if not self._committed:
            self.rollback()
        self._closed = True

    def commit(self, changes: Mapping[str, Any] | None = None) -> None:
        snapshot = self._require_active()
        if self._rolled_back:
            raise RuntimeError("Unit of Work has already been rolled back")
        if self._committed:
            raise RuntimeError("Unit of Work has already been committed")
        if changes is None:
            changes = self._changes()
        try:
            self._snapshot = self.backend.commit(base_revision=snapshot.revision, changes=changes, previous=snapshot)
        except CommittedTransactionError as error:
            self._snapshot = error.snapshot
            self._committed = True
            raise
        self._committed = True

    async def commit_async(self, changes: Mapping[str, Any]) -> None:
        await run_worker(self.commit, changes)

    def rollback(self) -> None:
        self._require_active()
        if self._committed:
            raise RuntimeError("a committed Unit of Work cannot be rolled back")
        self._rolled_back = True

    @property
    def current_snapshot(self) -> BackendSnapshot:
        return self._require_active()

    def _open(self, snapshot: BackendSnapshot) -> None:
        self._snapshot = snapshot
        for attr, name in self._MAPPING_STORES.items():
            setattr(self, attr, MappingRepository(snapshot.stores[name].data))
        for attr, name in self._INDEXED_STORES.items():
            setattr(self, attr, IndexedRepository(snapshot.stores[name].data))
        self.audit = ListRepository(snapshot.stores["audit.events"].data)
        self._entered = True

    def _changes(self) -> dict[str, Any]:
        stores = self._require_active().stores
        changes = {}
        for attr, name in {**self._MAPPING_STORES, **self._INDEXED_STORES, "audit": "audit.events"}.items():
            repository = getattr(self, attr)
            if repository.changed(stores[name].data):
                changes[name] = repository.export()
        return changes

    def _require_active(self) -> BackendSnapshot:
        if not self._entered or self._snapshot is None or self._closed:
            raise RuntimeError("Unit of Work is not active")
        return self._snapshot


__all__ = ["UnitOfWork"]
