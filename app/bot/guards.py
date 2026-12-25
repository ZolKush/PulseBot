"""Identity, authorization checks, and reusable PTB guard decorators."""

from __future__ import annotations

from collections.abc import Callable
from functools import wraps
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.ext import ContextTypes, ConversationHandler

from ..config import MENU_SUBSCRIPTION
from ..remnawave.account_state import may_deliver_link
from ..storage import UpdateAborted, authorized_users_snapshot, get_user_meta_copy
from ..users.staff import (
    can_manage_maintenance_meta,
    is_active_admin_meta,
    is_owner_meta,
    staff_public_signature,
    staff_title_label,
)


class StaffAccessLost(UpdateAborted):
    """The actor lost access while a handler waited for the storage lock."""


def checked_staff(
    meta: dict[str, Any] | None,
    permission: Callable[[dict[str, Any] | None], bool] | None = None,
) -> dict[str, Any]:
    if not meta or not is_active_admin_meta(meta) or (permission and not permission(meta)):
        raise StaffAccessLost()
    return meta


def is_private(update: Update) -> bool:
    return bool(update.effective_chat and update.effective_chat.type == ChatType.PRIVATE)


def get_user_id(update: Update) -> int | None:
    user = update.effective_user
    return int(user.id) if user else None


def is_admin(update: Update) -> bool:
    uid = get_user_id(update)
    return uid is not None and is_active_admin_meta(get_user_meta_copy(uid))


def has_subscriber_access(meta: dict[str, Any] | None) -> bool:
    if not meta:
        return False
    return bool(
        meta.get("role") == "admin"
        or (meta.get("service_tier") in {"subscriber", "unlimited_trial"} and may_deliver_link(meta))
    )


def staff_signature(update: Update, *, allow_alias: bool = True) -> str:
    uid = get_user_id(update)
    return staff_public_signature(get_user_meta_copy(uid) if uid is not None else None, allow_alias=allow_alias)


def staff_title(update: Update) -> str:
    uid = get_user_id(update)
    return staff_title_label(get_user_meta_copy(uid) if uid is not None else None)


async def reply_disabled(update: Update) -> None:
    message = update.effective_message
    if not message:
        return
    meta = get_user_meta_copy(get_user_id(update) or 0) or {}
    state = str(meta.get("access_state") or "blocked")
    texts = {
        "blocked": "🚫 Доступ к боту отключён\n\nВы отключены от данного бота по решению администрации.",
        "pending": "Заявка на доступ ожидает решения администратора.",
        "rejected": "Заявка на доступ была отклонена. Вы можете отправить новую позднее.",
        "logged_out": "Вы вышли из бота. Для возврата отправьте новую заявку на доступ.",
    }
    await message.reply_text(texts.get(state, "Доступ к боту сейчас отключён."))


async def reply_need_auth(update: Update) -> None:
    message = update.effective_message
    if not message:
        return
    meta = get_user_meta_copy(get_user_id(update) or 0) or {}
    state = str(meta.get("access_state") or "")
    if state == "blocked":
        await reply_disabled(update)
        return
    if state == "pending":
        await message.reply_text("Заявка на доступ уже отправлена и ожидает решения администратора.")
        return
    if meta.get("role") == "admin":
        await message.reply_text("Сессия администратора завершена. Войдите снова командой /auth.")
        return
    await message.reply_text(
        "Доступ предоставляется после одобрения администратором.",
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("🔐 Запросить доступ", callback_data="access:request")]]
        ),
    )


def require_private(func: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args: Any, **kwargs: Any):
        if not is_private(update):
            return ConversationHandler.END
        return await func(update, context, *args, **kwargs)

    return wrapper


Handler = Callable[..., Any]


def _require_access(role: str | None) -> Callable[[Handler], Handler]:
    def decorate(func: Handler) -> Handler:
        @wraps(func)
        async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args: Any, **kwargs: Any):
            if not await _ensure_access(update, role):
                return ConversationHandler.END
            try:
                return await func(update, context, *args, **kwargs)
            except StaffAccessLost:
                if update.effective_message:
                    await update.effective_message.reply_text("Недостаточно прав для выполнения действия.")
                return ConversationHandler.END

        return wrapper

    return decorate


require_auth = _require_access(None)
require_admin = _require_access("admin")
require_subscriber = _require_access("subscriber")
require_owner = _require_access("owner")
require_maintenance = _require_access("maintenance")


async def _ensure_access(update: Update, role: str | None) -> bool:
    if not is_private(update):
        return False
    uid = get_user_id(update)
    meta = get_user_meta_copy(uid) if uid is not None else None
    if not meta or meta.get("access_state", "approved") != "approved":
        await reply_need_auth(update)
        return False
    if not meta.get("enabled", True):
        await reply_disabled(update)
        return False
    message = update.effective_message
    if role == "admin" and meta.get("role") != "admin":
        if message:
            await message.reply_text("Доступ только для администратора.")
        return False
    if role == "subscriber" and not has_subscriber_access(meta):
        if message:
            await message.reply_text(
                "🔒 Этот раздел доступен подписчикам. Откройте раздел подключения, чтобы запросить тест или купить подписку.",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton(MENU_SUBSCRIPTION, callback_data="menu:subscription")]]
                ),
            )
        return False
    if role == "owner" and not is_owner_meta(meta):
        if message:
            await message.reply_text("Это действие доступно только руководителю сервиса.")
        return False
    if role == "maintenance" and not can_manage_maintenance_meta(meta):
        if message:
            await message.reply_text(
                "Техработами могут управлять инженер сопровождения, "
                "ведущий инженер сопровождения или руководитель сервиса."
            )
        return False
    return True


def display_name_from_meta(meta: dict[str, Any] | None) -> str:
    if not meta:
        return "пользователь"
    nickname = str(meta.get("nickname") or "").strip()
    if nickname:
        return nickname
    username = meta.get("username")
    if username:
        return f"@{username}"
    name = " ".join(str(value) for value in [meta.get("first_name"), meta.get("last_name")] if value)
    if name.strip():
        return name.strip()
    uid = meta.get("user_id")
    return str(uid) if uid is not None else "пользователь"


def display_name(update: Update) -> str:
    user = update.effective_user
    if not user:
        return "пользователь"
    meta = get_user_meta_copy(user.id)
    if meta:
        return display_name_from_meta(meta)
    if user.username:
        return f"@{user.username}"
    name = " ".join(value for value in [user.first_name, user.last_name] if value)
    return name if name else str(user.id)


def authorized_audience(*, exclude: set[int] | None = None, managers: bool = False) -> tuple[list[int], list[int]]:
    users: list[int] = []
    admins: list[int] = []
    profiles = authorized_users_snapshot(fields=("role", "access_state", "admin_level", "staff_title"))
    for key, meta in profiles.items():
        uid = int(key)
        if meta["access_state"] != "approved" or (exclude and uid in exclude):
            continue
        if meta["role"] == "admin":
            if not managers or can_manage_maintenance_meta(meta):
                admins.append(uid)
        elif not managers:
            users.append(uid)
    return sorted(users), sorted(admins)


def authorized_ids(role_filter: str | None = None, exclude: set[int] | None = None) -> list[int]:
    users, admins = authorized_audience(exclude=exclude)
    if role_filter is None:
        return sorted(users + admins)
    return {"user": users, "admin": admins}.get(role_filter, [])


def maintenance_manager_ids() -> list[int]:
    return authorized_audience(managers=True)[1]
