"""Durable Telegram outbox delivery."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter

from ..bot.guards import has_subscriber_access
from ..config import logger
from ..constants import OUTBOX_KIND_SERVER_PROBLEM
from ..remnawave.account_state import managed, may_deliver_link
from ..storage import (
    due_outbox,
    get_outbox_delivery,
    get_user_meta_copy,
    retire_outbox,
    update_outbox_recipient,
)
from ..subscriptions.connections import connection_outbox_payload
from ..tickets.notifications import redirect_muted_ticket
from ..users.staff import is_active_admin_meta, is_owner_meta
from .incident_delivery import current_notice, endpoint_key, incident_delivery_lock
from .outbox_state import (
    ACTIVE_RECIPIENT_STATUSES,
    DEAD_LETTER_STATUS,
    delivery_coordinates,
    parse_time,
    recipient_state,
    should_dead_letter,
)
from .payloads import deliver_payload
from .preferences import INCIDENT_KINDS, allowed
from .review_delivery import complete_review_registration
from .review_refs import OWNER_NOTICES, REVIEW_COMPLETION_TYPE, can_review
from .telegram_network import managed_delivery
from .telegram_rate import extend_flood_gate, flood_wait_remaining, retry_after_seconds

_PROCESS_LOCK = asyncio.Lock()
MAX_DELIVERIES_PER_RUN = 100
MAX_RUN_SECONDS = 10.0


def _suppression(event: dict[str, Any], meta: dict[str, Any] | None) -> str:
    kind = str(event.get("kind") or "")
    suppression = ""
    if (kind in OWNER_NOTICES or event["completion"].get("type") == REVIEW_COMPLETION_TYPE) and not can_review(
        meta, owner_only=kind in OWNER_NOTICES
    ):
        suppression = "delivery suppressed: review permissions revoked"
    elif not allowed(meta, kind, event["completion"]):
        suppression = "delivery suppressed: notification settings or access changed"
    elif kind == OUTBOX_KIND_SERVER_PROBLEM and event["completion"].get("endpoint", endpoint_key()) != endpoint_key():
        suppression = "delivery suppressed: Zabbix endpoint changed"
    elif kind in INCIDENT_KINDS and not current_notice(kind, event["completion"]):
        suppression = "delivery suppressed: obsolete incident"
    elif kind in {"incident_open", "incident_close"} and not has_subscriber_access(meta):
        suppression = "delivery suppressed: status access revoked"
    elif kind in {"remnawave_discrepancy", "remnawave_operation_conflict"} and not (
        is_active_admin_meta(meta) and is_owner_meta(meta)
    ):
        suppression = "delivery suppressed: recipient is no longer an active owner"
    elif kind == "remnawave_link" and (
        not meta or not managed(meta) or not may_deliver_link(meta) or not meta.get("enabled")
    ):
        suppression = "delivery suppressed: subscription link unavailable"
    elif (
        isinstance(meta, dict)
        and meta.get("access_state") == "blocked"
        and not bool(event.get("allow_blocked_delivery", False))
    ):
        suppression = "delivery suppressed: recipient is blocked"
    return suppression


async def _send(bot, uid: int, event: dict[str, Any], state: dict[str, Any], attempts: int) -> dict[str, Any]:
    meta = get_user_meta_copy(uid)
    if reason := _suppression(event, meta):
        return recipient_state(state, status="terminal", attempts=state["attempts"], error=reason)
    kind = event["kind"]
    try:
        payload = connection_outbox_payload(meta) if kind == "remnawave_link" and meta else event["payload"]
        with managed_delivery():
            message = await deliver_payload(bot, uid, payload)
    except (Forbidden, BadRequest) as exc:
        status = "terminal" if isinstance(exc, Forbidden) else DEAD_LETTER_STATUS
        logger.error(
            "Permanent delivery failure event=%s",
            event["id"],
            extra={"user_id": uid, "action": f"outbox_{status}", "error_type": type(exc).__name__, "result": status},
        )
        return recipient_state(state, status=status, attempts=attempts, error=type(exc).__name__)
    except (RetryAfter, NetworkError, OSError) as exc:
        if isinstance(exc, RetryAfter):
            delay = retry_after_seconds(exc, minimum=1.0) + 0.5
            await extend_flood_gate(delay)
        else:
            delay = min(3600.0, 2.0 ** min(attempts, 10))
        dead = should_dead_letter(event, attempts=attempts, now=datetime.now(timezone.utc), state=state)
        if dead:
            logger.error(
                "Delivery moved to dead letter event=%s",
                event["id"],
                extra={
                    "user_id": uid,
                    "action": "outbox_dead_letter",
                    "attempts": attempts,
                    "error_type": type(exc).__name__,
                },
            )
        else:
            logger.warning(
                "Delivery deferred",
                extra={
                    "user_id": uid,
                    "action": "outbox_retry",
                    "attempts": attempts,
                    "retry_sec": delay,
                    "error_type": type(exc).__name__,
                },
            )
        return recipient_state(
            state,
            status=DEAD_LETTER_STATUS if dead else "pending",
            attempts=attempts,
            error=type(exc).__name__,
            retry_after=delay,
        )
    except Exception as exc:
        logger.error(
            "Unexpected outbox delivery error event=%s recipient=%s type=%s", event["id"], uid, type(exc).__name__
        )
        return recipient_state(state, status=DEAD_LETTER_STATUS, attempts=attempts, error=type(exc).__name__)

    if event["completion"].get("type") != REVIEW_COMPLETION_TYPE:
        if attempts > 1:
            logger.info("Delivery succeeded after retry", extra={"user_id": uid, "attempts": attempts})
        return recipient_state(state, status="delivered", attempts=attempts)
    coordinates = delivery_coordinates(message, uid)
    if coordinates is None:
        return recipient_state(
            state, status=DEAD_LETTER_STATUS, attempts=attempts, error="Telegram response has no message coordinates"
        )
    return recipient_state(
        state,
        status="delivered_pending_registration",
        attempts=attempts,
        chat_id=coordinates[0],
        message_id=coordinates[1],
    )


async def _deliver(bot, source: str, event_id: str, uid: int) -> bool:
    current = get_outbox_delivery(source, event_id, uid)
    if current is None:
        return False
    event, state = current
    if event["kind"] == "incident_open":
        async with incident_delivery_lock(str(event["completion"].get("incident"))):
            if get_outbox_delivery(source, event_id, uid) != (event, state):
                return False
            return await _attempt(bot, source, event_id, uid, event, state)
    return await _attempt(bot, source, event_id, uid, event, state)


async def _attempt(bot, source: str, event_id: str, uid: int, event: dict[str, Any], state: dict[str, Any]) -> bool:
    if state["status"] not in ACTIVE_RECIPIENT_STATUSES or parse_time(state["next_attempt_at"]) > datetime.now(
        timezone.utc
    ):
        return False
    attempts = state["attempts"] + 1
    if state["status"] == "pending":
        if (
            source == "important"
            and event["kind"] == "ticket_created_admin"
            and not allowed(get_user_meta_copy(uid), event["kind"], event["completion"])
            and await redirect_muted_ticket(event_id)
        ):
            return True
        result = await _send(bot, uid, event, state, attempts)
        saved = await update_outbox_recipient(source, event_id, uid, (event, state), result)
        if not saved or result["status"] != "delivered_pending_registration":
            return True
        current = get_outbox_delivery(source, event_id, uid)
        if current != (event, result):
            return True
        state = result

    result = await complete_review_registration(
        bot, event_id=event_id, event=event, uid=uid, state=state, attempts=attempts
    )
    await update_outbox_recipient(source, event_id, uid, (event, state), result)
    return True


def _obsolete(source: str, event: dict[str, Any]) -> bool:
    kind = event["kind"]
    if source == "important" and kind == "incident_open":
        # Retain exact delivery receipts until the manual closure transaction consumes them.
        return False
    if source == "important" and (kind == "fail2ban_daily_digest" or kind.startswith("tls_certificate_")):
        return True
    return all(state["status"] in {"delivered", "terminal"} for state in event["recipients"].values())


async def process_outbox(bot) -> int:
    if _PROCESS_LOCK.locked() or flood_wait_remaining():
        return 0
    processed = 0
    async with _PROCESS_LOCK:
        clock = asyncio.get_running_loop().time
        deadline = clock() + MAX_RUN_SECONDS
        retired = await retire_outbox(_obsolete, MAX_DELIVERIES_PER_RUN, deadline)
        if retired >= MAX_DELIVERIES_PER_RUN or clock() >= deadline:
            return 0
        for source, event_id, uid in await due_outbox(MAX_DELIVERIES_PER_RUN - retired):
            if flood_wait_remaining() or clock() >= deadline:
                break
            processed += await _deliver(bot, source, event_id, uid)
    return processed


async def process_outbox_job(context) -> None:
    clock = asyncio.get_running_loop().time
    started = clock()
    count = await process_outbox(context.bot)
    if count:
        logger.info(
            "Delivery batch completed",
            extra={"action": "outbox", "processed": count, "duration_ms": round((clock() - started) * 1000)},
        )
