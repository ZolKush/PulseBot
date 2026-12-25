"""In-memory lookups derived from the last committed application records."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from .aggregates import ImportantData, UserData
from .normalization import optional_int

Coordinates = tuple[int, int, int]
Target = tuple[str, str]


def pending_point(uid: int, state: dict[str, Any]) -> Coordinates | None:
    if state.get("status") not in {"delivered_pending_registration", "dead_letter"}:
        return None
    chat = state.get("delivered_chat_id")
    message = state.get("delivered_message_id")
    return (uid, chat, message) if chat and message else None


def _coordinates(scope: str, record: dict[str, Any]) -> Iterable[Coordinates]:
    if scope == "outbox":
        if record.get("completion", {}).get("type") == "review_card":
            for uid, state in record["recipients"].items():
                if point := pending_point(int(uid), state):
                    yield point
        return
    refs = record.get("review_messages")
    if not isinstance(refs, dict):
        return
    for admin, entries in refs.items():
        for ref in entries if isinstance(entries, list) else [entries]:
            if isinstance(ref, dict):
                try:
                    yield int(admin), int(ref["chat_id"]), int(ref["message_id"])
                except (KeyError, TypeError, ValueError, OverflowError):
                    continue


class Indexes:
    def __init__(self, user: UserData, important: ImportantData):
        self.reviews: dict[Coordinates, set[Target]] = {}
        self.assignments: dict[str, int] = {}
        self.subscribers: dict[str, str] = {}
        self.trials: dict[str, str] = {}
        self.claims: dict[str, None] = {}
        self.owner: str | None = None
        self.pages: dict[str, dict[object, list[str]]] = {"authorized_users": {}, "service_requests": {}, "tickets": {}}
        for section in ("authorized_users", "service_requests", "outbox"):
            for key, record in getattr(user, section).items():
                self._index(section, key, record)
        for key, row in important.tickets.items():
            self._index("tickets", key, row)

    def publish(
        self, old: UserData | ImportantData, new: UserData | ImportantData, changes: dict[str, list[str]]
    ) -> None:
        for section, keys in changes.items():
            if section == "outbox" and isinstance(new, ImportantData):
                continue
            if section in self.pages:
                self.pages[section].clear()
            for key in keys:
                if section != "tickets":
                    scope = {"authorized_users": "access", "service_requests": "service", "outbox": "outbox"}[section]
                    for point in _coordinates(scope, getattr(old, section).get(key, {})):
                        self.link(point, (scope, key), False)
                self._index(section, key, getattr(new, section).get(key, {}))

    def link(self, point: Coordinates, target: Target, active: bool) -> None:
        if active:
            self.reviews.setdefault(point, set()).add(target)
        elif point in self.reviews:
            self.reviews[point].discard(target)
            if not self.reviews[point]:
                del self.reviews[point]

    def _index(self, section: str, key: str, record: dict[str, Any]) -> None:
        if section == "tickets":
            uid = optional_int(record.get("assignee_id"))
            if uid and record.get("status") != "closed":
                self.assignments[key] = uid
            else:
                self.assignments.pop(key, None)
            return
        if section == "authorized_users":
            scope = "access"
            if record.get("role") == "admin" and record.get("admin_level") == "owner":
                self.owner = key
            elif self.owner == key:
                self.owner = None
            if (
                record.get("is_paid")
                and record.get("service_tier") == "subscriber"
                and record.get("subscription_end_at")
            ):
                self.subscribers[key] = record["subscription_end_at"]
            else:
                self.subscribers.pop(key, None)
            if (
                record.get("connection_url")
                and record.get("trial_end_at")
                and record.get("role") != "admin"
                and record.get("service_tier") == "basic"
                and not record.get("is_paid")
                and not record.get("remnawave_id")
            ):
                self.trials[key] = record["trial_end_at"]
            else:
                self.trials.pop(key, None)
        elif section == "service_requests":
            scope = "service"
            if record.get("status") == "awaiting_link":
                self.claims[key] = None
            else:
                self.claims.pop(key, None)
        else:
            scope = "outbox"
        for point in _coordinates(scope, record):
            self.link(point, (scope, key), True)
