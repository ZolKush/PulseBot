"""Subscriber-facing RemnaWave states and quotas."""

from __future__ import annotations

from typing import Any

from ..bot.ui import html_escape
from .account_state import availability, cache_of, managed, panel_status


def _traffic(value: object, *, limit: bool = False) -> str:
    if type(value) is not int or value < 0:
        return "—"
    if limit and value == 0:
        return "без лимита"
    amount = float(value)
    for unit in ("Б", "КиБ", "МиБ", "ГиБ", "ТиБ", "ПиБ"):
        if amount < 1024 or unit == "ПиБ":
            formatted = f"{amount:.2f}".rstrip("0").rstrip(".").replace(".", ",")
            return f"{formatted} {unit}"
        amount /= 1024
    return "—"


def hwid_limit_label(cache: dict[str, Any]) -> str:
    limit = cache.get("hwid_limit")
    if limit is not None:
        return "без лимита" if limit == 0 else str(limit)
    global_hwid = availability.global_hwid
    if global_hwid is None or global_hwid[0] != cache.get("source"):
        return "по настройкам панели"
    settings = global_hwid[1]
    if not settings.enabled:
        return "по настройкам панели (глобальная проверка HWID выключена)"
    return f"по настройкам панели (глобальный лимит {settings.fallback_device_limit})"


def subscription_details(meta: dict[str, Any]) -> list[str]:
    if not managed(meta):
        return []
    cache = cache_of(meta)
    issue = meta.get("remnawave_issue")
    status = {
        "ACTIVE": "активна",
        "DISABLED": "приостановлена",
        "LIMITED": "достигнут лимит трафика",
        "EXPIRED": "срок истёк",
    }.get(panel_status(meta), "состояние уточняется")
    if issue:
        status = "аккаунт удалён в панели" if issue == "deleted" else "состояние уточняется"
    lines = [
        f"• Аккаунт подписки: <code>{html_escape(meta.get('subscription_name') or '—')}</code>",
        f"• Состояние подписки: <b>{status}</b>",
        f"• Трафик: <b>{_traffic(cache.get('traffic_used'))} / {_traffic(cache.get('traffic_limit'), limit=True)}</b>",
        f"• Зарегистрировано устройств: <b>{html_escape(str(cache.get('hwid_count', '—')))}</b> · "
        f"лимит: <b>{html_escape(hwid_limit_label(cache))}</b>",
    ]
    if not availability.is_fresh() or issue:
        lines.append("Показаны последние сохранённые сведения.")
    return lines
