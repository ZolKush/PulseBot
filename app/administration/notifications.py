"""Private staff preferences and owner editing of individual staff profiles."""

from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from ..bot.guards import checked_staff, get_user_id, require_admin
from ..bot.ui import btn_back, btn_home, clip_text, pager_row
from ..config import TZ
from ..messaging.preferences import (
    GROUPS,
    IMPORTANT_OFF,
    MANAGERS,
    OPTIONS,
    PRIORITIES,
    ZABBIX,
    normalize_preferences,
)
from ..storage import UserData, append_audit_entry, authorized_users_snapshot, get_user_meta_copy, update_user_data
from ..users.staff import can_manage_maintenance_meta, is_active_admin_meta, is_owner_meta, staff_internal_identity

PATTERN = r"^pref:(?:staff:[0-9]{1,9}|[0-9]{1,20}:[a-z0-9_]{1,24})$"
Screen = tuple[str, InlineKeyboardMarkup]


def _change(prefs: dict[str, Any], action: str, manager: bool) -> str:
    off = set(prefs["off"])
    if action.startswith(("on_", "off_")):
        mode, key = action.split("_", 1)
        if key not in OPTIONS or (key in MANAGERS and not manager):
            raise ValueError
        if mode == "on":
            off.discard(key)
        else:
            off.add(key)
        prefs["off"] = sorted(off)
        if key == "errors":
            return "home"
        return next((name for name, (_, keys) in GROUPS.items() if key in keys), "z" if key == "zabbix" else "t")
    if action in ("zall", "znone", "zhigh"):
        off.difference_update(ZABBIX)
        if action == "znone":
            off.update(ZABBIX)
        else:
            off.discard("zabbix")
            if action == "zhigh":
                off.update({"z0", "z1", "z2", "z3"})
        prefs["off"] = sorted(off)
        return "z"
    if action in ("all", "important", "reset"):
        prefs["off"] = sorted(IMPORTANT_OFF) if action == "important" else []
        if action == "reset":
            prefs.update(until=0, exceptions=False)
    elif action == "resume":
        prefs.update(until=0, exceptions=False)
    elif re.fullmatch(r"(full|except)_(1|8|24)", action):
        mode, hours = action.split("_")
        prefs.update(until=int(time.time()) + 3600 * int(hours), exceptions=mode == "except")
    else:
        raise ValueError
    return "home"


async def change_preferences(actor_id: int, target_id: int, action: str) -> str:
    def apply(data: UserData) -> str:
        actor = checked_staff(
            data.authorized_users.get(str(actor_id)), is_owner_meta if actor_id != target_id else None
        )
        target = checked_staff(data.authorized_users.get(str(target_id)))
        prefs = normalize_preferences(target.get("notification_preferences"))
        page = _change(prefs, action, can_manage_maintenance_meta(target))
        target["notification_preferences"] = prefs
        append_audit_entry(
            data,
            action="notification_preferences_changed",
            actor_meta=actor,
            target_user_id=target_id,
            details={"change": action},
        )
        return page

    return await update_user_data(apply)


def _employees(requested: int) -> Screen:
    profiles = authorized_users_snapshot(
        fields=(
            "role",
            "access_state",
            "enabled",
            "user_id",
            "first_name",
            "last_name",
            "username",
            "admin_level",
            "staff_title",
            "staff_alias",
            "staff_display_mode",
        )
    )
    staff = sorted((staff_internal_identity(m), uid) for uid, m in profiles.items() if is_active_admin_meta(m))
    total = max(1, (len(staff) + 7) // 8)
    page = min(requested, total - 1)
    rows = [
        [InlineKeyboardButton(clip_text(label, 64), callback_data=f"pref:{uid}:home")]
        for label, uid in staff[page * 8 : page * 8 + 8]
    ]
    if total > 1:
        rows.append(pager_row("pref:staff:", page, total))
    rows.append([btn_back("pref:0:home", "⬅️ Мои настройки")])
    return "👥 Уведомления сотрудников\nВыберите сотрудника.", InlineKeyboardMarkup(rows)


def _panel(actor: dict[str, Any], target: dict[str, Any], page: str) -> Screen:
    uid = target["user_id"]
    own = uid == actor["user_id"]
    manager = can_manage_maintenance_meta(target)
    prefs = normalize_preferences(target.get("notification_preferences"))
    off = set(prefs["off"])
    lines = ["🔔 Уведомления", "👤 Мои настройки" if own else "👤 " + staff_internal_identity(target)]
    paused = prefs["until"] > time.time()
    if paused:
        mode = "Кроме чрезвычайных событий и инцидентов" if prefs["exceptions"] else "Полная пауза"
        lines.append(f"🌙 {mode} до {datetime.fromtimestamp(prefs['until'], TZ):%d.%m.%Y %H:%M %Z}")
    else:
        lines.append("🟢 Без паузы")
    rows: list[list[InlineKeyboardButton]] = []

    def button(label: str, action: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(label, callback_data=f"pref:{uid}:{action}")

    def toggle(key: str, label: str) -> None:
        if key not in MANAGERS or manager:
            rows.append([button(f"{'❌' if key in off else '✅'} {label}", ("on_" if key in off else "off_") + key)])

    if page == "home":
        lines.append(
            "\n⚡ Только важные — высокая и чрезвычайная важность Zabbix, инциденты, срочные работы, просрочка, новые важные и критичные тикеты, ошибки бота."
        )
        for key, (title, choices) in GROUPS.items():
            visible = set(choices) - (set() if manager else MANAGERS)
            summary = f"{len(visible - off)}/{len(visible)}"
            if key == "z" and "zabbix" in off:
                summary = "выключено"
            rows.append([button(f"{title} · {summary}", key)])
        toggle("errors", "Ошибки бота")
        rows.append([button("⚡ Только важные", "important"), button("🔔 Все", "all")])
        if paused:
            rows.append([button("🔔 Возобновить сейчас", "resume")])
        rows.extend([[button("🌙 Настроить паузу", "pause")], [button("↩️ Сбросить настройки", "confirm")]])
        if is_owner_meta(actor):
            rows.append([btn_back("pref:staff:0", "👥 Настройки сотрудников")])
        rows.append([btn_back("administration:show", "⬅️ Администрирование"), btn_home()])
    elif page in GROUPS:
        title, choices = GROUPS[page]
        lines.append("\n" + title)
        if page == "z":
            lines.append("Общий выключатель также управляет предложениями по инцидентам. Выбор уровней сохраняется.")
            toggle("zabbix", "Уведомления Zabbix")
        if page == "m":
            lines.append(
                "Для уведомления должны быть включены тип работ и соответствующий этап. Просрочка настраивается отдельно."
            )
        if page == "i" and "zabbix" in off and manager:
            lines.append("Предложения приостановлены общим выключателем Zabbix.")
        for key, label in choices.items():
            toggle(key, label)
        if page == "z":
            rows.extend(
                [
                    [button("⚡ Высокая и чрезвычайная", "zhigh")],
                    [button("Выбрать все", "zall"), button("Снять все", "znone")],
                ]
            )
        if page == "t":
            lines.append("Фильтры срочности действуют на новые обращения. Личные назначения и ответы приходят всегда.")
            lines.append("Если получателей нет, новый тикет получит руководитель даже во время паузы.")
            for key, label in PRIORITIES.items():
                toggle(key, label)
    elif page == "pause":
        lines.append("Выберите режим. Обязательные сообщения и резервная доставка руководителю сохраняются.")
        rows.extend(
            [[button("🔕 Полная пауза", "full")], [button("🚨 Оставить чрезвычайные события и инциденты", "except")]]
        )
    elif page in ("full", "except"):
        lines.append("Продолжительность полной паузы" if page == "full" else "Продолжительность паузы с исключениями")
        rows.append(
            [button(label, f"{page}_{hours}") for hours, label in [(1, "1 час"), (8, "8 часов"), (24, "24 часа")]]
        )
    elif page == "confirm":
        lines.append("Включить все категории и снять паузу?")
        rows.append([button("✅ Сбросить настройки", "reset")])
    if page != "home":
        rows.append([button("⬅️ Уведомления", "home")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


@require_admin
async def notifications_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    actor_id = get_user_id(update)
    if not query or not actor_id or not isinstance(query.data, str) or not re.fullmatch(PATTERN, query.data):
        return
    _, target, page = query.data.split(":")
    await query.answer()
    if target == "staff":
        checked_staff(get_user_meta_copy(actor_id), is_owner_meta)
        screen = _employees(int(page))
    else:
        uid = int(target) or actor_id
        if page not in {*GROUPS, "home", "confirm", "pause", "full", "except"}:
            try:
                page = await change_preferences(actor_id, uid, page)
            except ValueError:
                return
        actor = checked_staff(get_user_meta_copy(actor_id), is_owner_meta if uid != actor_id else None)
        screen = _panel(actor, checked_staff(get_user_meta_copy(uid)), page)
    try:
        await query.edit_message_text(screen[0], reply_markup=screen[1])
    except BadRequest as error:
        if "message is not modified" not in str(error).lower():
            raise
