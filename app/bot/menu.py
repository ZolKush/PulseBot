"""Main menu presentation and callbacks."""

from __future__ import annotations

from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from ..config import (
    MENU_ADMINISTRATION,
    MENU_MAINT,
    MENU_REQUESTS,
    MENU_STATUS,
    MENU_SUBSCRIPTION,
    MENU_TICKET,
    MENU_USERS,
)
from ..messaging.message_cleanup import record_navigation_result
from ..storage import get_user_meta_copy
from ..users.staff import can_manage_maintenance_meta
from .guards import get_user_id, has_subscriber_access, is_admin, require_auth
from .ui import clip_html_message, safe_edit_or_reply


def main_menu_inline_kb_for_meta(meta: dict[str, Any] | None) -> InlineKeyboardMarkup:
    is_admin_user = bool(meta and meta.get("role") == "admin")
    rows: list[list[InlineKeyboardButton]] = []
    if has_subscriber_access(meta):
        rows.append(
            [
                InlineKeyboardButton(MENU_STATUS, callback_data="menu:status"),
                InlineKeyboardButton(MENU_SUBSCRIPTION, callback_data="menu:subscription"),
            ]
        )
    else:
        rows.append([InlineKeyboardButton(MENU_SUBSCRIPTION, callback_data="menu:subscription")])
    rows.append([InlineKeyboardButton(MENU_TICKET, callback_data="menu:ticket")])
    if is_admin_user:
        rows.append(
            [
                InlineKeyboardButton(MENU_USERS, callback_data="menu:users"),
                InlineKeyboardButton(MENU_REQUESTS, callback_data="product:requests"),
            ]
        )
        administration_row: list[InlineKeyboardButton] = []
        if can_manage_maintenance_meta(meta):
            administration_row.append(InlineKeyboardButton(MENU_MAINT, callback_data="menu:maint"))
        administration_row.append(InlineKeyboardButton(MENU_ADMINISTRATION, callback_data="administration:show"))
        rows.append(administration_row)
    rows.append([InlineKeyboardButton("ℹ️ Помощь", callback_data="menu:help")])
    return InlineKeyboardMarkup(rows)


def main_menu_inline_kb(update: Update) -> InlineKeyboardMarkup:
    uid = get_user_id(update)
    return main_menu_inline_kb_for_meta(get_user_meta_copy(uid) if uid is not None else None)


def main_menu_text(is_admin_user: bool, text: str = "Меню:") -> str:
    if text == "Меню:":
        title = "👑 <b>Админ-панель</b>" if is_admin_user else "👤 <b>Главное меню</b>"
        return f"{title}\n\nВыберите раздел:"
    return text


async def show_main_menu(update: Update, text: str = "Меню:") -> None:
    query = update.callback_query
    markup = main_menu_inline_kb(update)
    text = clip_html_message(main_menu_text(is_admin(update), text=text))
    message = update.effective_message
    if query:
        await query.answer()
        if message:
            result = await safe_edit_or_reply(message, text, reply_markup=markup)
        elif update.effective_chat:
            result = await update.effective_chat.send_message(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        else:
            return
    elif message:
        result = await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    else:
        return
    await record_navigation_result(update, result)


@require_auth
async def menu_home_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await show_main_menu(update)
