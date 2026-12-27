"""Copy-only reads of committed aggregates and their derived indexes."""

from __future__ import annotations

import copy
import threading
from collections.abc import Callable, Mapping
from typing import Any, NamedTuple

from ..users.staff import staff_public_signature
from .aggregates import ImportantData, UserData
from .indexes import Indexes, Target
from .normalization import optional_int


class Page(NamedTuple):
    items: list[dict[str, Any]]
    total: int
    page: int
    pages: int


def _page(keys: list[str], rows: Mapping[str, dict[str, Any]], page: int, size: int, *, summary: bool = False) -> Page:
    pages = max(1, (len(keys) + size - 1) // size)
    page = max(0, min(page, pages - 1))
    items = [rows[k] for k in keys[page * size : (page + 1) * size]]
    if summary:
        items = [{k: v for k, v in row.items() if k != "messages"} for row in items]
    return Page(copy.deepcopy(items), len(keys), page, pages)


class StorageQueries:
    def __init__(self) -> None:
        self._user = UserData()
        self._important = ImportantData()
        self._publish_lock = threading.RLock()
        self._indexes = Indexes(self._user, self._important)

    def zabbix_alerts(self) -> dict[str, Any]:
        with self._publish_lock:
            return copy.deepcopy(self._important.zabbix_alerts)

    def incident(self, key: str) -> dict[str, Any] | None:
        with self._publish_lock:
            return copy.deepcopy(self._important.zabbix_alerts.get("incidents", {}).get(key))

    def assigned_tickets(self) -> dict[str, int]:
        with self._publish_lock:
            return self._indexes.assignments.copy()

    def lifecycle_candidates(self) -> tuple[dict[str, str], dict[str, str], tuple[str, ...], str | None]:
        with self._publish_lock:
            indexes = self._indexes
            return indexes.subscribers.copy(), indexes.trials.copy(), tuple(indexes.claims), indexes.owner

    def review_message_targets(self, admin_id: int, chat_id: int, message_id: int) -> frozenset[Target]:
        with self._publish_lock:
            return frozenset(self._indexes.reviews.get((admin_id, chat_id, message_id), ()))

    def user_meta(self, user_id: int) -> dict[str, Any] | None:
        with self._publish_lock:
            meta = self._user.authorized_users.get(str(user_id))
            return copy.deepcopy(meta) if isinstance(meta, dict) else None

    def authorized_users(
        self, *, fields: tuple[str, ...] | None = None, remote_id: int | None = None
    ) -> dict[str, dict[str, Any]]:
        with self._publish_lock:
            result = {}
            for key, meta in self._user.authorized_users.items():
                if remote_id is not None and meta.get("remnawave_id") != remote_id:
                    continue
                if fields is None:
                    result[key] = copy.deepcopy(meta)
                    continue
                selected = {}
                for field in fields:
                    value = meta.get(field)
                    selected[field] = copy.deepcopy(value) if isinstance(value, (list, dict)) else value
                result[key] = selected
            return result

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

    def user_page(
        self, group: str, page: int, size: int, order: Callable[[dict[str, Any]], tuple[int, str, int] | None]
    ) -> Page:
        with self._publish_lock:
            users = self._user.authorized_users
            cache = self._indexes.pages["authorized_users"]
            if group not in cache:
                fields = (
                    "user_id",
                    "first_name",
                    "last_name",
                    "nickname",
                    "username",
                    "role",
                    "access_state",
                    "enabled",
                    "admin_level",
                    "service_tier",
                    "is_paid",
                )
                ordered = []
                for key, meta in users.items():
                    rank = order({field: meta.get(field) for field in fields})
                    if rank is not None:
                        ordered.append((rank, key))
                cache[group] = [key for _, key in sorted(ordered)]
            return _page(cache[group], users, page, size)

    def request_page(self, statuses: set[str], exclude_kind: str, page: int, size: int) -> Page:
        with self._publish_lock:
            requests = self._user.service_requests
            cache = self._indexes.pages["service_requests"]
            group = (frozenset(statuses), exclude_kind)
            if group not in cache:
                cache[group] = sorted(
                    (
                        k
                        for k, row in requests.items()
                        if row.get("status") in statuses and row.get("kind") != exclude_kind
                    ),
                    key=lambda key: (str(requests[key].get("created_at") or ""), int(requests[key].get("id", 0) or 0)),
                    reverse=True,
                )
            return _page(cache[group], requests, page, size)

    def ticket_page(self, viewer: int | None, page: int, size: int) -> tuple[Page, dict[str, int]]:
        with self._publish_lock:
            tickets = self._important.tickets
            cache = self._indexes.pages["tickets"]
            assignments = self._indexes.assignments
            if viewer not in cache:
                # The active ordering depends on the viewer. Bound concurrent staff views.
                if len(cache) >= 8:
                    cache.pop(next(iter(cache)))
                if viewer is None:
                    cache[viewer] = sorted(
                        (k for k, row in tickets.items() if row.get("status") == "closed"),
                        key=lambda key: str(tickets[key].get("closed_at") or tickets[key].get("updated_at") or ""),
                        reverse=True,
                    )
                else:

                    def order(key: str) -> tuple[int, int]:
                        uid = assignments.get(key)
                        return (0 if not uid else 1 if uid == viewer else 2, -int(key))

                    cache[viewer] = sorted(
                        (k for k, row in tickets.items() if row.get("status") != "closed"), key=order
                    )
            keys = cache[viewer]
            counts = {}
            if viewer is not None:
                mine = sum(uid == viewer for uid in assignments.values())
                counts = {"unpicked": len(keys) - len(assignments), "mine": mine, "others": len(assignments) - mine}
            return _page(keys, tickets, page, size, summary=True), counts

    def ticket_quota_inputs(self, user_id: int) -> tuple[bool, list[tuple[object, object]]]:
        # Called inside the same writer lock as creation. No history is needed.
        with self._publish_lock:
            creations: list[tuple[object, object]] = []
            for row in self._important.tickets.values():
                if optional_int(row.get("user_id")) != user_id:
                    continue
                if row.get("status") != "closed":
                    return True, []
                creations.append((user_id, row.get("created_at")))
            return False, creations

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
