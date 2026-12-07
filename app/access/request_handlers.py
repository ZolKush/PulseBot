from __future__ import annotations

import re
from datetime import datetime
from typing import Any, cast

from telegram import Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes, ConversationHandler

from ..bot.guards import (
    authorized_ids,
    display_name,
    require_admin,
    require_private,
)
from ..config import TZ, logger
from ..messaging.outbox import message_payload
from ..messaging.review_sync import review_completion, sync_access_review_messages
from ..remnawave.client import PanelClient
from ..remnawave.usernames import USERNAME_FORMAT, USERNAME_TAKEN
from ..storage import get_user_meta_copy, make_outbox_event
from .operations import AccessReviewAction, registration_needs_username, review_access, submit_access_request
from .views import (
    ACCESS_NOTIFICATION_TEXTS,
    ACCESS_RESULT_TEXTS,
    ACCESS_REVIEW_RESULT_TEXTS,
    access_request_card,
    access_request_markup,
    access_request_markup_descriptor,
)


@require_private
async def access_request_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    message = update.effective_message
    if query:
        await query.answer()
    user = update.effective_user
    if not user or not message:
        return

    requested_at = datetime.now(TZ)
    admin_ids = authorized_ids(role_filter="admin")
    notification_event = None
    if admin_ids:
        pending_meta: dict[str, object] = {
            "user_id": user.id,
            "username": user.username,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "access_state": "pending",
        }
        notification_event = make_outbox_event(
            kind="access_request",
            recipient_ids=admin_ids,
            payload=message_payload(
                access_request_card(pending_meta),
                reply_markup=access_request_markup_descriptor(user.id),
            ),
            completion=review_completion(
                scope="access",
                target_id=user.id,
                generation=requested_at.isoformat(),
            ),
        )

    result = await submit_access_request(
        user_id=user.id,
        username=user.username,
        first_name=user.first_name,
        last_name=user.last_name,
        requested_at=requested_at,
        notification_event=notification_event,
    )
    suffix = (
        "\n\nСейчас нет активного администратора; заявка сохранена." if result == "created" and not admin_ids else ""
    )
    text = ACCESS_RESULT_TEXTS[result] + suffix
    if query:
        await query.edit_message_text(text)
    else:
        await message.reply_text(text)


_USER_CARD_APPROVAL = re.compile(r"users:(?:accessapply:approve|toggleapply):(\d+)")
ACCESS_USERNAME_INPUT = "access_username_input"
_REVIEW_CONTEXT = "access_username_review"
_RETRY_TEXT = {
    "invalid_username": USERNAME_FORMAT,
    "username_taken": USERNAME_TAKEN,
    "username_unavailable": "Проверка имени в RemnaWave временно недоступна. Повторите ввод позже или нажмите /cancel.",
}


def user_card_needs_username(callback_data: object) -> bool:
    target = _USER_CARD_APPROVAL.fullmatch(callback_data) if isinstance(callback_data, str) else None
    return bool(target and registration_needs_username(get_user_meta_copy(int(target[1])) or {}))


async def _submit_review(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    action: AccessReviewAction,
    target_user_id: int,
    *,
    requested_at: str | None = None,
    username: str | None = None,
    panel: PanelClient | None = None,
) -> tuple[str, dict[str, Any] | None]:
    actor = update.effective_user
    if actor is None:
        return "denied", None
    desired = {"approve": "approved", "reject": "rejected", "block": "blocked"}[action]
    outcome, meta = await review_access(
        actor_id=actor.id,
        actor_name=display_name(update),
        target_user_id=target_user_id,
        action=action,
        reviewed_at=datetime.now(TZ),
        notification_event=make_outbox_event(
            kind=f"access_{desired}",
            recipient_ids=[target_user_id],
            payload=message_payload(ACCESS_NOTIFICATION_TEXTS[desired], parse_mode=None),
            allow_blocked_delivery=desired == "blocked",
        ),
        requested_at=requested_at,
        remnawave_username=username,
        panel=panel,
    )
    if outcome == "updated":
        logger.info(
            "Access request %s target_uid=%s by admin=%s",
            action,
            target_user_id,
            actor.id,
            extra={"user_id": actor.id, "action": f"access_{action}"},
        )
    return outcome, meta


async def _refresh_access_card(
    update: Update, context: ContextTypes.DEFAULT_TYPE, target_user_id: int, meta: dict[str, Any]
) -> None:
    if getattr(context, "bot", None) is not None:
        await sync_access_review_messages(context.bot, target_user_id)
    if update.callback_query is not None:
        try:
            await update.callback_query.edit_message_text(
                access_request_card(meta),
                parse_mode=ParseMode.HTML,
                reply_markup=access_request_markup(meta),
            )
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                logger.warning(
                    "Could not refresh access card target_uid=%s: %s",
                    target_user_id,
                    exc,
                    extra={"action": "access_card_refresh"},
                )


@require_admin
async def access_review_cb(update: Update, context: ContextTypes.DEFAULT_TYPE, *, ask_username: bool = False):
    query = update.callback_query
    actor = update.effective_user
    if not query or not actor:
        return ConversationHandler.END
    match = re.fullmatch(r"access:(approve|reject|block):(\d+)", query.data or "")
    if match:
        action = cast(AccessReviewAction, match[1])
        target_user_id = int(match[2])
    else:
        card_match = _USER_CARD_APPROVAL.fullmatch(query.data or "") if ask_username else None
        if not card_match:
            return ConversationHandler.END
        action = "approve"
        target_user_id = int(card_match[1])
    if target_user_id == actor.id:
        await query.answer("Нельзя изменить собственный доступ этой кнопкой.", show_alert=True)
        return ConversationHandler.END

    outcome, meta = await _submit_review(update, context, action, target_user_id)
    if outcome == "username_required":
        if ask_username and meta is not None and context.user_data is not None and update.effective_message:
            context.user_data[_REVIEW_CONTEXT] = (target_user_id, meta.get("access_requested_at"))
            await query.answer()
            await update.effective_message.reply_text(
                f"Заявка ZeroNet #{target_user_id}. {USERNAME_FORMAT} Для отмены нажмите /cancel."
            )
            return ACCESS_USERNAME_INPUT
        await query.answer(_RETRY_TEXT["username_unavailable"], show_alert=True)
        return ConversationHandler.END
    if outcome == "updated":
        await query.answer("Решение сохранено.")
    else:
        await query.answer(ACCESS_REVIEW_RESULT_TEXTS.get(outcome, "Заявка уже обработана."), show_alert=True)
    if meta is not None:
        await _refresh_access_card(update, context, target_user_id, meta)
    return ConversationHandler.END


@require_admin
async def access_username_text(update: Update, context: ContextTypes.DEFAULT_TYPE, *, panel: PanelClient):
    message = update.effective_message
    pending = context.user_data.get(_REVIEW_CONTEXT) if context.user_data is not None else None
    if message is None or not pending:
        return ConversationHandler.END
    target_user_id, requested_at = pending
    outcome, meta = await _submit_review(
        update, context, "approve", target_user_id, requested_at=requested_at, username=message.text or "", panel=panel
    )
    if outcome in _RETRY_TEXT:
        await message.reply_text(_RETRY_TEXT[outcome])
        return ACCESS_USERNAME_INPUT
    if context.user_data is not None:
        context.user_data.pop(_REVIEW_CONTEXT, None)
    if outcome == "updated":
        await message.reply_text("Регистрация одобрена. Имя аккаунта RemnaWave зарезервировано.")
    else:
        await message.reply_text(ACCESS_REVIEW_RESULT_TEXTS.get(outcome, "Заявка уже обработана."))
    if meta is not None:
        await _refresh_access_card(update, context, target_user_id, meta)
    return ConversationHandler.END


__all__ = [
    "access_request_cb",
    "access_review_cb",
]
