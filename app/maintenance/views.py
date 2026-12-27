"""Maintenance texts and inline keyboards."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from ..bot.ui import SEP, html_escape, humanize_hhmm, humanize_until
from ..config import TZ, TZ_NAME
from .policy import MAINT_SCOPE_ALL, minutes_to_hhmm, scope_line

MAINTENANCE_START_HEADING = "🛠 <b>Плановые технические работы начались</b>"
MAINTENANCE_SCHEDULE_HEADING = "🗓 <b>Техработы запланированы</b>"
MAINTENANCE_CANCEL_HEADING = "❌ <b>Техработы отменены</b>"


def format_datetime_short(value: datetime) -> str:
    return value.astimezone(TZ).strftime("%d.%m.%Y %H:%M")


def _maintenance_type_line(urgency: object) -> str:
    label = "срочные" if str(urgency or "").lower() == "urgent" else "плановые"
    return f"• Тип: <b>{label}</b>"


def format_maintenance(
    scope: str, urgency: str, hours: int, minutes: int, author: str, *, label: str = "", indefinite: bool = False
) -> str:
    now = datetime.now(TZ).strftime("%d.%m.%Y %H:%M")
    heading = "🚨 <b>Начались срочные технические работы</b>" if urgency == "urgent" else MAINTENANCE_START_HEADING
    estimate = (
        "⏳ Срок окончания уточняется"
        if indefinite
        else f"• Оценка простоя: <b>{html_escape(humanize_hhmm(hours, minutes))}</b>"
    )
    suffix = "\n\nВ работе сервиса возможны перебои. О завершении сообщим дополнительно." if urgency == "urgent" else ""
    return (
        f"{heading}\n"
        f"{SEP}\n"
        f"{scope_line(scope, label)}\n"
        f"{_maintenance_type_line(urgency)}\n"
        f"{estimate}\n"
        f"• Ответственный: <b>{html_escape(author)}</b>\n"
        f"• Старт: <code>{html_escape(now)}</code> ({html_escape(TZ_NAME)}){suffix}"
    )


def format_scheduled_maintenance(
    scope: str, start_at: datetime, end_at: datetime, author: str, *, label: str = ""
) -> str:
    return (
        f"{MAINTENANCE_SCHEDULE_HEADING}\n"
        f"{SEP}\n"
        f"{scope_line(scope, label)}\n"
        f"• Начало: <code>{html_escape(format_datetime_short(start_at))}</code> ({html_escape(TZ_NAME)})\n"
        f"• Окончание: <code>{html_escape(format_datetime_short(end_at))}</code> ({html_escape(TZ_NAME)})\n"
        f"• Ответственный: <b>{html_escape(author)}</b>"
    )


def maintenance_control_keyboard(maintenance_id: str, indefinite: bool = False) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Завершить", callback_data=f"maint:endconfirm:{maintenance_id}"),
                InlineKeyboardButton(
                    "⏳ Указать срок" if indefinite else "⏳ Продлить", callback_data=f"maint:extend:{maintenance_id}"
                ),
            ],
            [InlineKeyboardButton("🏠 Меню", callback_data="menu:home")],
        ]
    )


def maintenance_end_confirm_keyboard(maintenance_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ Подтвердить завершение", callback_data=f"maint:end:{maintenance_id}")],
            [InlineKeyboardButton("⬅️ Назад", callback_data=f"maint:cancelend:{maintenance_id}")],
            [InlineKeyboardButton("🏠 Меню", callback_data="menu:home")],
        ]
    )


def scheduled_control_keyboard(scheduled_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🚨 Объявить техработы сейчас", callback_data="maint:mode:announce")],
            [InlineKeyboardButton("❌ Отменить план", callback_data=f"maint:schedcancel:{scheduled_id}")],
            [InlineKeyboardButton("🏠 Меню", callback_data="menu:home")],
        ]
    )


def scheduled_cancel_confirm_keyboard(scheduled_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "✅ Подтвердить отмену",
                    callback_data=f"maint:schedcancelconfirm:{scheduled_id}",
                )
            ],
            [InlineKeyboardButton("⬅️ Назад", callback_data=f"maint:schedcancelback:{scheduled_id}")],
            [InlineKeyboardButton("🏠 Меню", callback_data="menu:home")],
        ]
    )


def maintenance_notice_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Меню", callback_data="menu:home")]])


def maintenance_delivery_status(users_count: int, admins_count: int) -> str:
    return (
        "Уведомления сохранены в надёжной очереди:\n"
        f"• Пользователи: {users_count}\n"
        f"• Админы (кроме инициатора): {admins_count}"
    )


def maintenance_menu_text(scheduled: dict[str, Any] | None = None) -> str:
    lines = ["<b>Техработы</b>", "", "Выберите действие:"]
    if scheduled:
        lines.extend(["", scheduled_panel_text(scheduled)])
    return "\n".join(lines)


def maintenance_panel_text(maintenance: dict[str, Any]) -> str:
    hours, minutes = minutes_to_hhmm(int(maintenance.get("duration_min", 0) or 0))
    started_at = _parse_datetime(maintenance.get("started_at"))
    expected_end = _parse_datetime(maintenance.get("expected_end"))
    lines = [
        "🚨 <b>Идут срочные технические работы</b>"
        if maintenance.get("urgency") == "urgent"
        else "🛠 <b>Техработы идут</b>",
        SEP,
        scope_line(str(maintenance.get("scope", MAINT_SCOPE_ALL)), str(maintenance.get("scope_label") or "")),
        _maintenance_type_line(maintenance.get("urgency")),
        "⏳ Срок окончания уточняется"
        if maintenance.get("indefinite")
        else f"• Оценка простоя: <b>{html_escape(humanize_hhmm(hours, minutes))}</b>",
    ]
    if started_at:
        lines.append(f"• Старт: <code>{html_escape(format_datetime_short(started_at))}</code> ({html_escape(TZ_NAME)})")
    if expected_end:
        lines.append(
            f"• Плановое окончание: <code>{html_escape(format_datetime_short(expected_end))}</code> ({html_escape(TZ_NAME)})"
        )
    lines.extend(["", "Выберите действие:"])
    return "\n".join(lines)


def scheduled_panel_text(scheduled: dict[str, Any]) -> str:
    start_at = _parse_datetime(scheduled.get("scheduled_start"))
    end_at = _parse_datetime(scheduled.get("scheduled_end"))
    lines = [
        MAINTENANCE_SCHEDULE_HEADING,
        SEP,
        scope_line(str(scheduled.get("scope", MAINT_SCOPE_ALL)), str(scheduled.get("scope_label") or "")),
    ]
    if start_at:
        lines.append(f"• Начало: <code>{html_escape(format_datetime_short(start_at))}</code> ({html_escape(TZ_NAME)})")
    if end_at:
        lines.append(f"• Окончание: <code>{html_escape(format_datetime_short(end_at))}</code> ({html_escape(TZ_NAME)})")
    lines.append("• Уведомления уйдут за 3 суток, 12 часов и 30 минут до начала, а также в момент старта.")
    return "\n".join(lines)


def maintenance_extend_notice(
    maintenance: dict[str, Any],
    hours: int,
    minutes: int,
    author: str,
    *,
    first: bool = False,
) -> str:
    expected_end = _parse_datetime(maintenance.get("expected_end"))
    end_text = format_datetime_short(expected_end) if expected_end else "-"
    heading = "⏳ <b>Техработы продлены</b>"
    if maintenance.get("urgency") == "urgent":
        heading = (
            "⏱ <b>Установлен срок окончания срочных работ</b>"
            if first
            else "⏳ <b>Срочные технические работы продлены</b>"
        )
    return (
        f"{heading}\n"
        f"{SEP}\n"
        f"{scope_line(str(maintenance.get('scope', MAINT_SCOPE_ALL)), str(maintenance.get('scope_label') or ''))}\n"
        f"{_maintenance_type_line(maintenance.get('urgency'))}\n"
        f"• Новый ориентир простоя: <b>{html_escape(humanize_hhmm(hours, minutes))}</b>\n"
        f"• Плановое окончание: <code>{html_escape(end_text)}</code> ({html_escape(TZ_NAME)})\n"
        f"• Ответственный: <b>{html_escape(author)}</b>\n\n"
        "Спасибо за понимание 🙏"
    )


def maintenance_end_notice(
    maintenance: dict[str, Any],
    author: str,
    ended_at: datetime | None = None,
) -> str:
    ended_at = ended_at or datetime.now(TZ)
    title = "Срочные технические работы завершены" if maintenance.get("urgency") == "urgent" else "Техработы завершены"
    return (
        f"✅ <b>{title}</b>\n"
        f"{SEP}\n"
        f"{scope_line(str(maintenance.get('scope', MAINT_SCOPE_ALL)), str(maintenance.get('scope_label') or ''))}\n"
        f"{_maintenance_type_line(maintenance.get('urgency'))}\n"
        f"• Завершение: <code>{html_escape(format_datetime_short(ended_at))}</code> ({html_escape(TZ_NAME)})\n"
        f"• Ответственный: <b>{html_escape(author)}</b>\n\n"
        "Спасибо за терпение 🙌"
    )


def maintenance_active_reminder_text(maintenance: dict[str, Any]) -> str:
    return "⚠️ <b>Техработы превысили заявленный срок простоя</b>\n\n" + maintenance_panel_text(maintenance)


def maintenance_scheduled_soon_notice(scheduled: dict[str, Any], remaining_min: int) -> str:
    start_at = _parse_datetime(scheduled.get("scheduled_start"))
    end_at = _parse_datetime(scheduled.get("scheduled_end"))
    author = scheduled.get("author_name") if scheduled.get("author_signature_version") == 1 else "Техническая поддержка"
    return (
        "🗓 <b>Скоро начнутся техработы</b>\n"
        f"{SEP}\n"
        f"{scope_line(str(scheduled.get('scope', MAINT_SCOPE_ALL)), str(scheduled.get('scope_label') or ''))}\n"
        f"• До начала: <b>{html_escape(humanize_until(remaining_min))}</b>\n"
        f"• Начало: <code>{html_escape(format_datetime_short(start_at) if start_at else '-')}</code> ({html_escape(TZ_NAME)})\n"
        f"• Окончание: <code>{html_escape(format_datetime_short(end_at) if end_at else '-')}</code> ({html_escape(TZ_NAME)})\n"
        f"• Ответственный: <b>{html_escape(str(author))}</b>"
    )


def maintenance_scheduled_cancel_notice(scheduled: dict[str, Any]) -> str:
    start_at = _parse_datetime(scheduled.get("scheduled_start"))
    return (
        f"{MAINTENANCE_CANCEL_HEADING}\n"
        f"{SEP}\n"
        f"{scope_line(str(scheduled.get('scope', MAINT_SCOPE_ALL)), str(scheduled.get('scope_label') or ''))}\n"
        f"• Планировались на: <code>{html_escape(format_datetime_short(start_at) if start_at else '-')}</code> ({html_escape(TZ_NAME)})\n\n"
        "Ранее анонсированные работы проводиться не будут."
    )


def maintenance_scheduled_start_notice(scheduled: dict[str, Any]) -> str:
    end_at = _parse_datetime(scheduled.get("scheduled_end"))
    author = scheduled.get("author_name") if scheduled.get("author_signature_version") == 1 else "Техническая поддержка"
    return (
        f"{MAINTENANCE_START_HEADING}\n"
        f"{SEP}\n"
        f"{scope_line(str(scheduled.get('scope', MAINT_SCOPE_ALL)), str(scheduled.get('scope_label') or ''))}\n"
        f"{_maintenance_type_line('planned')}\n"
        f"• Плановое окончание: <code>{html_escape(format_datetime_short(end_at) if end_at else '-')}</code> ({html_escape(TZ_NAME)})\n"
        f"• Ответственный: <b>{html_escape(str(author))}</b>"
    )


def _parse_datetime(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value or ""))
    except (TypeError, ValueError):
        return None
