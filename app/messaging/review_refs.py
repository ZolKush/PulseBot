"""Persist and retire Telegram review cards by message coordinates."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from ..storage import UserData, get_outbox_delivery, update_review_message, update_user_data
from ..users.staff import is_active_admin_meta, is_owner_meta
from .outbox_state import delivery_coordinates, recipient_state

REVIEW_COMPLETION_TYPE = "review_card"
OWNER_NOTICES = frozenset({"payment_reported", "renewal_payment_reported"})


def can_review(meta: dict[str, Any] | None, *, owner_only: bool) -> bool:
    return is_active_admin_meta(meta) and (not owner_only or is_owner_meta(meta))


def review_completion(*, scope: str, target_id: int, generation: str) -> dict[str, Any]:
    if scope not in {"access", "service"}:
        raise ValueError(f"unsupported review-card scope: {scope}")
    return {
        "type": REVIEW_COMPLETION_TYPE,
        "scope": scope,
        "target_id": int(target_id),
        "generation": str(generation),
    }


@dataclass(frozen=True, slots=True)
class PendingReview:
    event_id: str
    event: dict[str, Any]
    state: dict[str, Any]

    def current(self, admin_id: int) -> bool:
        return get_outbox_delivery("user", self.event_id, admin_id) == (self.event, self.state)


@dataclass(frozen=True, slots=True)
class ReviewRef:
    scope: str
    target_id: int
    admin_id: int
    chat_id: int
    message_id: int
    generation: str
    owner_only: bool

    def matches(self, raw: dict[str, Any]) -> bool:
        return (
            delivery_coordinates(raw) == (self.chat_id, self.message_id)
            and str(raw.get("generation") or "") == self.generation
            and bool(raw.get("owner_only")) == self.owner_only
        )

    def attached_to(self, record: dict[str, Any]) -> bool:
        field = "access_requested_at" if self.scope == "access" else "created_at"
        if self.generation and self.generation != str(record.get(field) or ""):
            return False
        return any(self.matches(raw) for raw in _refs(record, self.admin_id))


def _refs(record: dict[str, Any], admin_id: int) -> list[dict[str, Any]]:
    refs = record.get("review_messages")
    raw = refs.get(str(admin_id)) if isinstance(refs, dict) else None
    # v1 stored one reference per staff member.
    return [raw] if isinstance(raw, dict) else raw if isinstance(raw, list) else []


def review_references(scope: str, target_id: int, record: dict[str, Any]) -> Iterator[ReviewRef]:
    refs = record.get("review_messages")
    if not isinstance(refs, dict):
        return
    for key in refs:
        try:
            admin_id = int(key)
        except (TypeError, ValueError, OverflowError):
            continue
        for raw in _refs(record, admin_id):
            if admin_id > 0 and isinstance(raw, dict) and (coords := delivery_coordinates(raw)):
                yield ReviewRef(
                    scope,
                    target_id,
                    admin_id,
                    *coords,
                    str(raw.get("generation") or ""),
                    bool(raw.get("owner_only")),
                )


def _record_for(data: UserData, scope: str, key: str) -> dict[str, Any] | None:
    records = data.authorized_users if scope == "access" else data.service_requests
    return records.get(key)


def _forget(
    record: dict[str, Any], admin_id: int, chat_id: int, message_id: int, only: ReviewRef | None = None
) -> bool:
    refs = _refs(record, admin_id)
    remaining = [
        raw for raw in refs if delivery_coordinates(raw) != (chat_id, message_id) or (only and not only.matches(raw))
    ]
    if len(refs) == len(remaining):
        return False
    if remaining:
        record["review_messages"][str(admin_id)] = remaining
    else:
        record["review_messages"].pop(str(admin_id))
    return True


async def register_review_reference(
    completion: object,
    recipient_id: int,
    message: Any,
    *,
    pending: PendingReview | None = None,
) -> tuple[ReviewRef, bool] | None:
    """Only attach a delivered card while its recipient, event and generation remain valid."""

    if not isinstance(completion, dict) or completion.get("type") != REVIEW_COMPLETION_TYPE:
        return None
    scope = str(completion.get("scope") or "")
    generation = str(completion.get("generation") or "")
    try:
        target_id = int(completion.get("target_id", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        return None
    coordinates = delivery_coordinates(message, recipient_id)
    if scope not in {"access", "service"} or target_id <= 0 or not generation or not coordinates:
        return None
    owner_only = pending is not None and pending.event["kind"] in OWNER_NOTICES
    ref = ReviewRef(scope, target_id, recipient_id, *coordinates, generation, owner_only)

    def register(data: UserData) -> bool | None:
        if pending and not pending.current(recipient_id):
            return None
        current = _record_for(data, scope, str(target_id))
        if not can_review(data.authorized_users.get(str(recipient_id)), owner_only=owner_only):
            if current is not None:
                _forget(current, recipient_id, *coordinates, only=ref)
            return None
        field = "access_requested_at" if scope == "access" else "created_at"
        if current is None or str(current.get(field) or "") != generation:
            return False
        refs = _refs(current, recipient_id)
        if any(ref.matches(raw) for raw in refs):
            return True
        kept = [raw for raw in refs if delivery_coordinates(raw) != coordinates]
        entry: dict[str, Any] = {"chat_id": ref.chat_id, "message_id": ref.message_id, "generation": generation}
        if owner_only:
            entry["owner_only"] = True
        if not isinstance(current.get("review_messages"), dict):
            current["review_messages"] = {}
        current["review_messages"][str(recipient_id)] = [*kept[-19:], entry]
        return True

    registered = await update_user_data(register)
    return (ref, registered) if registered is not None else None


def _finish_pending(data: UserData, key: str, admin_id: int, chat_id: int, message_id: int) -> bool:
    event = data.outbox.get(key)
    if not event or event["completion"].get("type") != REVIEW_COMPLETION_TYPE:
        return False
    recipients = event["recipients"]
    state = recipients.get(str(admin_id))
    if not state or state["status"] not in {"delivered_pending_registration", "dead_letter"}:
        return False
    if (state["delivered_chat_id"], state["delivered_message_id"]) != (chat_id, message_id):
        return False
    # Telegram already accepted the message. Navigation only cancels its pending edit.
    recipients[str(admin_id)] = recipient_state(state, status="delivered", attempts=state["attempts"])
    if all(item["status"] in {"delivered", "terminal"} for item in recipients.values()):
        del data.outbox[key]
    return True


async def remove_review_references_for_message(
    *,
    admin_id: int,
    chat_id: int,
    message_id: int,
    only: ReviewRef | None = None,
) -> int:
    """Retire all links on navigation, or only the specified failed edit."""

    if admin_id <= 0 or not chat_id or message_id <= 0:
        return 0

    def remove(data: UserData, targets: frozenset[tuple[str, str]]) -> int:
        removed = 0
        for scope, key in targets:
            if only and (scope, key) != (only.scope, str(only.target_id)):
                continue
            if scope == "outbox":
                removed += _finish_pending(data, key, admin_id, chat_id, message_id)
                continue
            record = _record_for(data, scope, key)
            if record:
                removed += _forget(record, admin_id, chat_id, message_id, only)
        return removed

    return await update_review_message(admin_id, chat_id, message_id, remove)
