"""Global PTB guards and fallbacks."""

from __future__ import annotations

import contextlib

from telegram import Update
from telegram.ext import ApplicationHandlerStop

from ..config import logger
from ..storage import get_user_meta_copy
from .guards import get_user_id, reply_need_auth


async def fallback_text(update, context) -> None:
    message = update.effective_message
    if not message:
        return
    meta = get_user_meta_copy(get_user_id(update) or 0)
    if not meta or meta.get("access_state") != "approved":
        await reply_need_auth(update)
        return
    if not meta.get("enabled", True):
        return
    await message.reply_text("Не понимаю команду. Используйте /menu для меню или /help для подсказок.")


async def blocked_user_guard(update: Update, context) -> None:
    """Completely ignore every update produced by a blocked account."""
    user = update.effective_user
    if user is None:
        return
    meta = get_user_meta_copy(user.id)
    if isinstance(meta, dict) and meta.get("access_state") == "blocked":
        raise ApplicationHandlerStop


async def unhandled_callback(update: Update, context) -> None:
    query = update.callback_query
    if query is None:
        return
    user_id = update.effective_user.id if update.effective_user else None
    logger.warning(
        "Unknown or expired button",
        extra={"user_id": user_id, "action": "unhandled_callback"},
    )
    with contextlib.suppress(Exception):
        await query.answer(
            "Эта кнопка устарела. Откройте меню заново командой /menu.",
            show_alert=True,
        )
