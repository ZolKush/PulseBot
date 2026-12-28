"""Personal staff notification categories. Missing settings keep delivery enabled."""

from __future__ import annotations

import time
from typing import Any

from ..constants import OUTBOX_KIND_SERVER_PROBLEM
from ..users.staff import can_manage_maintenance_meta, is_active_admin_meta, is_owner_meta

ZABBIX = {
    "z0": "⚪ Не классифицирована",
    "z1": "ℹ️ Информация",
    "z2": "🟡 Предупреждение",
    "z3": "🟠 Средняя",
    "z4": "🔴 Высокая",
    "z5": "🚨 Чрезвычайная",
}
MAINTENANCE = {
    "urgent": "🚨 Срочные работы",
    "planned": "🗓 Плановые работы",
    "warning": "🔔 Напоминания о начале",
    "extend": "⏳ Продление и установка срока",
    "end": "✅ Завершение",
    "cancel": "❌ Отмена и пропуск",
    "overdue": "⚠️ Превышение срока",
}
INCIDENTS = {
    "offer": "📢 Предложения объявить инцидент",
    "recover": "🟢 Предложения завершить инцидент",
    "opened": "🚨 Объявленные инциденты",
    "closed": "✅ Завершённые инциденты",
}
TICKETS = {
    "new": "🆕 Новые обращения",
    "returned": "🔄 Возврат в очередь",
    "taken": "🫳 Принятие коллегой",
    "transfer": "👥 Передача между коллегами",
    "done": "✅ Закрытие",
}
PRIORITIES = {"p1": "🔥 Критично", "p2": "⚠️ Важно", "p3": "📋 Обычно"}
GROUPS = {
    "z": ("📡 Zabbix", ZABBIX),
    "m": ("🛠 Технические работы", MAINTENANCE),
    "i": ("🚨 Инциденты", INCIDENTS),
    "t": ("🎫 Тикеты", TICKETS),
}
MANAGERS = {"overdue", "offer", "recover"}
OPTIONS = {"zabbix", "errors", *ZABBIX, *MAINTENANCE, *INCIDENTS, *TICKETS, *PRIORITIES}
IMPORTANT_OFF = {"z0", "z1", "z2", "z3", "planned", "warning", "cancel", "p3", "taken", "transfer", "done", "returned"}

_TICKET_KINDS = {
    "ticket_created_admin": "new",
    "ticket_orphaned_admin": "returned",
    "ticket_assigned_admin": "taken",
    "ticket_transferred_admin": "transfer",
    "ticket_closed_admin": "done",
}
_MAINT_KINDS = {
    "maintenance_schedule_warning": "warning",
    "maintenance_extended": "extend",
    "maintenance_ended": "end",
    "maintenance_schedule_cancelled": "cancel",
    "maintenance_schedule_expired": "cancel",
    "maintenance_schedule_invalid": "cancel",
}
INCIDENT_KINDS = {
    "incident_offer": "offer",
    "incident_recovery": "recover",
    "incident_open": "opened",
    "incident_close": "closed",
}


def normalize_preferences(raw: Any) -> dict[str, Any]:
    value = raw if isinstance(raw, dict) else {}
    off = value.get("off")
    until = value.get("until")
    return {
        "off": sorted({x for x in off if isinstance(x, str) and x in OPTIONS}) if isinstance(off, list) else [],
        "until": until if type(until) is int and 0 < until < 253370764800 else 0,
        "exceptions": value.get("exceptions") is True,
    }


def allowed(meta: dict[str, Any] | None, kind: str, details: dict[str, Any]) -> bool:
    """Apply the same rules to a new recipient and each later delivery attempt."""
    base = kind.removesuffix("_attachment")
    if details.get("ticket_fallback"):
        return is_active_admin_meta(meta) and is_owner_meta(meta)
    if base in {"ticket_user_reply", "ticket_transferred_assignee"}:
        return is_active_admin_meta(meta)
    keys: set[str] = set()
    priority = False
    if kind == "bot_error":
        if not is_active_admin_meta(meta) or (details.get("owner_only") and not is_owner_meta(meta)):
            return False
        keys.add("errors")
    elif kind == OUTBOX_KIND_SERVER_PROBLEM:
        keys.add("zabbix")
        if "severity" in details:
            keys.add(f"z{details['severity']}")
        priority = "z5" in keys
    elif kind in INCIDENT_KINDS:
        category = INCIDENT_KINDS[kind]
        keys.add(category)
        if category in MANAGERS:
            keys.add("zabbix")
        priority = True
    elif base in _TICKET_KINDS:
        keys.add(_TICKET_KINDS[base])
        if "new" in keys:
            keys.add(details.get("urgency", "p3"))
    elif kind.startswith("maintenance_"):
        if kind.startswith("maintenance_admin_reminder_"):
            keys.add("overdue")
        else:
            keys.add(details.get("urgency", "planned"))
            if kind in _MAINT_KINDS:
                keys.add(_MAINT_KINDS[kind])
    else:
        return True

    if not meta or meta.get("access_state") != "approved" or not meta.get("enabled", True):
        return False
    if (keys & MANAGERS or details.get("managers_only")) and not can_manage_maintenance_meta(meta):
        return False
    if not is_active_admin_meta(meta):
        if details.get("staff_only"):
            return False
        return (kind.startswith("maintenance_") or kind in {"incident_open", "incident_close"}) and meta.get(
            "role"
        ) == "user"

    prefs = normalize_preferences(meta.get("notification_preferences"))
    if keys.intersection(prefs["off"]):
        return False
    return prefs["until"] <= time.time() or (priority and prefs["exceptions"])
