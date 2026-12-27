"""Reliable maintenance notification creation."""

from __future__ import annotations

from typing import Any

from ..bot.guards import authorized_audience
from ..messaging.audience import filtered
from ..messaging.payloads import message_payload
from ..storage import ImportantData, enqueue_important_outbox, make_outbox_event


def make_maintenance_notice_event(
    *,
    author_id: int | None,
    text: str,
    kind: str,
    urgency: str = "planned",
) -> tuple[dict[str, Any] | None, int, int]:
    user_ids, admin_ids = authorized_audience()
    if author_id in admin_ids:
        admin_ids.remove(author_id)
    details = {"urgency": urgency}
    admin_ids = filtered(admin_ids, kind, details)
    recipient_ids = user_ids + admin_ids
    if not recipient_ids:
        return None, 0, 0
    event = make_outbox_event(
        kind=kind,
        completion=details,
        recipient_ids=recipient_ids,
        payload=message_payload(
            text,
            reply_markup=[[{"text": "🏠 Меню", "callback_data": "menu:home"}]],
        ),
    )
    return event, len(user_ids), len(admin_ids)


def enqueue_maintenance_notice(cfg: ImportantData, event: dict[str, Any] | None) -> None:
    if event:
        enqueue_important_outbox(cfg, event)


__all__ = ["enqueue_maintenance_notice", "make_maintenance_notice_event"]
