"""Persist and refresh Telegram review cards across all administrators."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection
from typing import Any

from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter

from ..config import logger
from ..storage import get_service_request_copy, get_user_meta_copy, review_message_targets, service_requests_snapshot
from .review_refs import (
    PendingReview,
    ReviewRef,
    can_review,
    register_review_reference,
    remove_review_references_for_message,
    review_completion,
    review_references,
)
from .telegram_network import managed_delivery
from .telegram_rate import extend_flood_gate, flood_wait_remaining, retry_after_seconds


async def record_review_delivery(
    bot: Any,
    completion: object,
    recipient_id: int,
    message: Any,
    *,
    pending: PendingReview | None = None,
) -> bool:
    """Attach a delivered message to its canonical request generation."""

    delivery = await register_review_reference(completion, recipient_id, message, pending=pending)
    if delivery is None:
        return True
    ref, registered = delivery
    return await _refresh(bot, ref, registered=registered, pending=pending) != "retryable"


def _is_not_modified(exc: BadRequest) -> bool:
    return "message is not modified" in str(exc).lower()


def _is_terminal_edit_error(exc: BadRequest) -> bool:
    text = str(exc).lower()
    return any(
        marker in text
        for marker in (
            "message to edit not found",
            "message can't be edited",
            "message can\u2019t be edited",
            "chat not found",
            "message_id_invalid",
        )
    )


async def _edit_card(
    bot: Any,
    *,
    chat_id: int,
    message_id: int,
    render: Callable[[], tuple[str, Any] | None],
) -> str:
    attempts = 3
    for attempt in range(1, attempts + 1):
        if flood_wait_remaining():
            return "retryable"
        card = render()
        if card is None:
            return "terminal"
        text, reply_markup = card
        try:
            with managed_delivery():
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_markup,
                )
        except BadRequest as exc:
            if _is_not_modified(exc):
                return "ok"
            if _is_terminal_edit_error(exc):
                return "terminal"
            error: BaseException = exc
        except Forbidden:
            return "terminal"
        except RetryAfter as exc:
            delay = retry_after_seconds(exc, minimum=1.0) + 0.5
            await extend_flood_gate(delay)
            logger.warning(
                "Review card refresh rate-limited chat=%s message=%s retry_after=%s",
                chat_id,
                message_id,
                round(delay, 3),
                extra={"action": "review_card_edit_rate_limited"},
            )
            return "retryable"
        except (NetworkError, OSError) as exc:
            error = exc
        else:
            return "ok"

        if attempt == attempts:
            logger.warning(
                "Review card refresh deferred chat=%s message=%s type=%s attempts=%s",
                chat_id,
                message_id,
                error.__class__.__name__,
                attempts,
                extra={"action": "review_card_edit"},
            )
            return "retryable"
        await asyncio.sleep(0.2 * attempt)
    return "retryable"


def _render_card(ref: ReviewRef, actor: dict[str, Any]) -> tuple[str, Any] | None:
    if ref.scope == "access":
        from ..access.views import access_request_card, access_request_markup

        current = get_user_meta_copy(ref.target_id)
        if current is None or not ref.attached_to(current):
            return None
        return access_request_card(current), access_request_markup(current)

    from ..subscriptions.requests.views import request_card, request_markup

    current = get_service_request_copy(ref.target_id)
    if current is None or not ref.attached_to(current):
        return None
    meta = get_user_meta_copy(int(current.get("user_id", 0) or 0)) or {}
    return request_card(current, meta), request_markup(current, actor)


async def _refresh(bot: Any, ref: ReviewRef, *, registered: bool = True, pending: PendingReview | None = None) -> str:
    def render() -> tuple[str, Any] | None:
        # A retry may follow navigation, a replaced message or a permission change.
        if pending and not pending.current(ref.admin_id):
            return None
        actor = get_user_meta_copy(ref.admin_id)
        if actor is None or not can_review(actor, owner_only=ref.owner_only):
            return None
        targets = review_message_targets(ref.admin_id, ref.chat_id, ref.message_id)
        if not registered:
            if any(scope != "outbox" for scope, _ in targets):
                return None
            return "⚠️ Эта карточка относится к уже завершённой или заменённой заявке.", None
        if (ref.scope, str(ref.target_id)) not in targets:
            return None
        return _render_card(ref, actor)

    result = await _edit_card(bot, chat_id=ref.chat_id, message_id=ref.message_id, render=render)
    if registered and result == "terminal":
        await remove_review_references_for_message(
            admin_id=ref.admin_id, chat_id=ref.chat_id, message_id=ref.message_id, only=ref
        )
    return result


async def _sync(
    bot: Any,
    scope: str,
    target_id: int,
    record: dict[str, Any] | None,
    exclude: Collection[tuple[int, int]] = (),
) -> None:
    if not record or not record.get("review_messages"):
        return
    semaphore = asyncio.Semaphore(4)

    async def refresh(ref: ReviewRef) -> None:
        async with semaphore:
            await _refresh(bot, ref)

    await asyncio.gather(
        *(
            refresh(ref)
            for ref in review_references(scope, target_id, record)
            if (ref.chat_id, ref.message_id) not in exclude
        )
    )


async def sync_access_review_messages(bot: Any, target_user_id: int) -> None:
    await _sync(bot, "access", target_user_id, get_user_meta_copy(target_user_id))


async def sync_service_review_messages(bot: Any, request_id: int, *, exclude: Collection[tuple[int, int]] = ()) -> None:
    await _sync(bot, "service", request_id, get_service_request_copy(request_id), exclude)


async def sync_service_review_messages_for_user(
    bot: Any, user_id: int, *, exclude: Collection[tuple[int, int]] = ()
) -> None:
    """Refresh every request card affected by a mutation of one user."""

    requests = service_requests_snapshot(user_id=user_id)
    for request in sorted(requests.values(), key=lambda row: int(row.get("id") or 0)):
        request_id = int(request.get("id") or 0)
        if request_id > 0:
            await _sync(bot, "service", request_id, request, exclude)


__all__ = [
    "record_review_delivery",
    "review_completion",
    "sync_access_review_messages",
    "sync_service_review_messages",
    "sync_service_review_messages_for_user",
]
