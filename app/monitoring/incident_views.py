"""Private incident panels and public templates with no technical trigger details."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from ..bot.ui import btn_back, btn_home, clip_text, pager_row
from ..config import TZ
from ..messaging.payloads import message_payload

Row = dict[str, Any]
Screen = tuple[str, InlineKeyboardMarkup]
TEMPLATES = {"partial": "⚠️ Возможны перебои", "down": "🔴 Сервер недоступен", "close": "✅ Завершить инцидент"}


def _stamp(clock: int) -> str:
    try:
        return datetime.fromtimestamp(clock, TZ).strftime("%d.%m.%Y %H:%M %Z")
    except (ValueError, OverflowError, OSError):
        return "время неизвестно"


def _duration(row: Row) -> str:
    seconds = max(0, row.get("recovered_at", int(time.time())) - row["started_at"])
    hours, minutes = divmod(seconds // 60, 60)
    if hours:
        return f"{hours} ч {minutes} мин"
    return f"{minutes} мин" if minutes else "меньше минуты"


def _location(row: Row) -> str:
    names = row["hosts"]
    title = "Сервер" if len(names) == 1 else "Серверы"
    return f"🖥 {title} — " + clip_text(", ".join(names.values()), 2500)


def public_text(row: Row, template: str) -> str:
    location = _location(row)
    if template == "close":
        subject = "сервера" if len(row["hosts"]) == 1 else "серверов"
        return (
            f"✅ Работа {subject} восстановлена\n\n{location}\n🟢 Инцидент устранён.\n"
            f"⏱ Продолжительность инцидента — {_duration(row)}.\n\n"
            "Сервис снова доступен. Спасибо за терпение и понимание!"
        )
    if template == "down":
        impact = "Сервер временно недоступен." if len(row["hosts"]) == 1 else "Серверы временно недоступны."
        return (
            f"🚨 Зафиксирован инцидент\n\n{location}\n🔴 {impact}\n\n"
            "Специалисты принимают все необходимые меры для восстановления доступности. "
            "О восстановлении сообщим дополнительно. Приносим извинения за доставленные неудобства."
        )
    return (
        f"⚠️ Зафиксирован инцидент\n\n{location}\n\nВозможны временные перебои с подключением.\n\n"
        "Специалисты уже работают над устранением неисправности. О восстановлении сообщим дополнительно."
    )


def _description(row: Row) -> str:
    return (
        f"{_location(row)}\n⚠️ {clip_text(row['name'], 240)} · #{row['event_id']}\n"
        f"🕒 Начало — {_stamp(row['started_at'])}"
    )


def prompt(row: Row) -> dict[str, Any]:
    key = row["key"]
    if row["state"] == "proposed":
        text = (
            "🚨 Зафиксировано чрезвычайное событие\n\n"
            + _description(row)
            + "\n👁 Подтверждено в Zabbix\n\nУведомить пользователей об инциденте?"
        )
        buttons = [
            [("📢 Объявить инцидент", f"inc:offer:{key}")],
            [("🔍 Подробнее", "status:alert:issues"), ("Пропустить", f"inc:skip:{key}")],
        ]
    else:
        text = recovery_text(row)
        buttons = [
            [(TEMPLATES["close"], f"inc:finish:{key}")],
            [("🔍 Проверить состояние", f"inc:check:{key}")],
            [("⏳ Напомнить через 15 минут", f"inc:later:{key}")],
        ]
    return message_payload(
        text,
        parse_mode=None,
        reply_markup=[[{"text": label, "callback_data": data} for label, data in group] for group in buttons],
    )


def recovery_text(row: Row) -> str:
    return (
        "🟢 Zabbix зафиксировал восстановление\n\n"
        + _description(row)
        + f"\n🕒 Восстановление — {_stamp(row['recovered_at'])}\n⏱ Продолжительность — {_duration(row)}\n\n"
        "Убедитесь в стабильности работы сервера перед завершением инцидента."
    )


def notice(text: str) -> Screen:
    return text, InlineKeyboardMarkup([[btn_back("inc:list:0", "🚨 Инциденты")], [btn_home()]])


def dashboard(records: list[Row], page: int) -> Screen:
    total = max(1, (len(records) + 7) // 8)
    page = min(page, total - 1)
    groups = {
        "proposed": ("📢", "Предложено"),
        "announced": ("🔴", "Активных"),
        "recovery_pending": ("🟢", "Ожидают завершения"),
    }
    lines = ["🚨 Инциденты", ""]
    for state, (icon, label) in groups.items():
        lines.append(f"{icon} {label} — {sum(row['state'] == state for row in records)}")
    rows = []
    for row in records[page * 8 : page * 8 + 8]:
        icon = groups[row["state"]][0]
        if row.get("recurring"):
            icon = "⚠️"
        names = clip_text(", ".join(row["hosts"].values()), 36)
        rows.append(
            [InlineKeyboardButton(f"{icon} {names} · {_duration(row)}", callback_data=f"inc:view:{row['key']}")]
        )
    if total > 1:
        rows.append(pager_row("inc:list:", page, total))
    rows.extend(
        [
            [InlineKeyboardButton("🔄 Обновить", callback_data=f"inc:list:{page}")],
            [btn_back("status:hosts:0", "⬅️ К инфраструктуре"), btn_home()],
        ]
    )
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def card(row: Row, manager: bool) -> Screen:
    key = row["key"]
    text = _description(row)
    rows = []
    if row["state"] == "proposed":
        text = "📢 Предложение объявить инцидент\n\n" + text
        if manager:
            text += "\n\nВыберите сообщение для пользователей."
            for mode in ("partial", "down"):
                rows.append([InlineKeyboardButton(TEMPLATES[mode], callback_data=f"inc:{mode}:{key}")])
    elif row["state"] == "recovery_pending":
        text = recovery_text(row)
        if row.get("recurring"):
            text += "\n⚠️ Проблема возникла повторно. Завершение временно недоступно."
        elif manager:
            rows.extend(
                [
                    [InlineKeyboardButton(TEMPLATES["close"], callback_data=f"inc:close:{key}")],
                    [InlineKeyboardButton("⏳ Напомнить через 15 минут", callback_data=f"inc:later:{key}")],
                ]
            )
    else:
        text = f"🚨 Активный инцидент · {_duration(row)}\n\n{text}\n\n{TEMPLATES[row['template']]}"
    rows.append([InlineKeyboardButton("🔍 Проверить состояние", callback_data=f"inc:check:{key}")])
    rows.append([btn_back("inc:list:0", "⬅️ К инцидентам"), btn_home()])
    return text, InlineKeyboardMarkup(rows)
