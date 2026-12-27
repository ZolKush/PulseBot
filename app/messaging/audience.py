"""Choose recipients without changing access, roles or the monitoring inventory."""

from __future__ import annotations

from typing import Any

from ..bot.guards import has_subscriber_access
from ..storage import authorized_users_snapshot, get_user_meta_copy
from ..users.staff import is_active_admin_meta, is_owner_meta
from .preferences import allowed

FIELDS = ("user_id", "role", "enabled", "access_state", "admin_level", "staff_title", "notification_preferences")


def staff_for(kind: str, details: dict[str, Any]) -> list[int]:
    profiles = authorized_users_snapshot(fields=FIELDS)
    return sorted(
        int(uid) for uid, meta in profiles.items() if is_active_admin_meta(meta) and allowed(meta, kind, details)
    )


def ticket_targets(urgency: str) -> tuple[list[int], bool]:
    targets = staff_for("ticket_created_admin", {"urgency": urgency})
    if targets:
        return targets, False
    profiles = authorized_users_snapshot(fields=FIELDS)
    return [int(uid) for uid, m in profiles.items() if is_active_admin_meta(m) and is_owner_meta(m)], True


def incident_targets(kind: str, author: int, delivered: set[int] | None = None) -> list[int]:
    profiles = authorized_users_snapshot(
        fields=FIELDS + ("service_tier", "remnawave_id", "remnawave_issue", "remnawave_cache")
    )
    return sorted(
        int(uid)
        for uid, meta in profiles.items()
        if int(uid) != author
        and (delivered is None or int(uid) in delivered)
        and has_subscriber_access(meta)
        and allowed(meta, kind, {})
    )


def filtered(ids: list[int], kind: str, details: dict[str, Any]) -> list[int]:
    return [uid for uid in ids if allowed(get_user_meta_copy(uid), kind, details)]
