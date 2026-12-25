"""Atomic mutations for subscription and trial requests."""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta
from typing import Any

from ...bot.ui import html_escape
from ...messaging.payloads import message_payload
from ...remnawave.account_state import managed, user_changes_available, uses_panel
from ...storage import (
    UserData,
    append_audit_entry,
    enqueue_user_outbox,
    make_outbox_event,
    next_service_request_id,
)
from ...users.staff import (
    is_admin_meta,
    is_billing_exempt_meta,
    is_owner_meta,
    staff_public_signature,
)
from ..connections import CONNECTION_URL_KEY, connection_outbox_payload, is_valid_connection_url
from ..policy import (
    DEFAULT_TRIAL_DURATION_HOURS,
    MAX_CUSTOM_TRIAL_DURATION_HOURS,
    MIN_CUSTOM_TRIAL_DURATION_HOURS,
    PLAN_MONTHS,
    subscription_price,
)
from . import state


def approved_admin_ids(config: UserData) -> list[int]:
    result: list[int] = []
    for key, meta in config.authorized_users.items():
        if not isinstance(meta, dict) or meta.get("role") != "admin":
            continue
        if meta.get("access_state") != "approved" or not bool(meta.get("enabled", True)):
            continue
        with contextlib.suppress(TypeError, ValueError):
            result.append(int(meta.get("user_id", key)))
    return sorted(set(result))


def owner_meta_from_config(config: UserData) -> dict[str, Any] | None:
    for meta in config.authorized_users.values():
        if isinstance(meta, dict) and is_owner_meta(meta):
            return meta
    return None


def queue_message(
    config: UserData,
    *,
    recipient_ids: list[int],
    kind: str,
    text: str,
    reply_markup: list[list[dict[str, str]]] | None = None,
    parse_mode: str | None = "HTML",
    completion: dict[str, Any] | None = None,
) -> None:
    if not recipient_ids:
        return
    enqueue_user_outbox(
        config,
        make_outbox_event(
            kind=kind,
            recipient_ids=recipient_ids,
            payload=message_payload(text, reply_markup=reply_markup, parse_mode=parse_mode),
            completion=completion,
        ),
    )


def find_active_request(
    config: UserData,
    *,
    user_id: int,
    kind: str,
) -> dict[str, Any] | None:
    for request in config.service_requests.values():
        if not isinstance(request, dict):
            continue
        if int(request.get("user_id", 0) or 0) != user_id or request.get("kind") != kind:
            continue
        if request.get("status") in state.ACTIVE_REQUEST_STATUSES:
            return request
    return None


def create_request(
    config: UserData,
    *,
    kind: str,
    user_id: int,
    status: str = "pending",
    comment: str | None = None,
    target_end_at: str | None = None,
) -> dict[str, Any]:
    request_id = next_service_request_id(config)
    timestamp = state.now_iso()
    request = {
        "id": request_id,
        "kind": kind,
        "status": status,
        "user_id": user_id,
        "created_at": timestamp,
        "updated_at": timestamp,
        "comment": comment,
        "target_end_at": target_end_at,
        "claimed_by_id": None,
        "claimed_at": None,
        "reviewed_by_id": None,
        "reviewed_at": None,
        "payment_reported_at": timestamp if status == "payment_reported" else None,
    }
    if kind in {"purchase", "renewal"}:
        user = config.authorized_users.get(str(user_id), {})
        request.update(amount_rub=subscription_price(config.product_settings, user), period_months=PLAN_MONTHS)
    config.service_requests[str(request_id)] = request
    return request


def cancel_active_requests(
    config: UserData,
    *,
    user_id: int,
    reason: str,
    exclude_request_id: int | None = None,
    kinds: set[str] | None = None,
) -> int:
    cancelled = 0
    for key, request in list(config.service_requests.items()):
        if not isinstance(request, dict):
            continue
        if int(request.get("user_id", 0) or 0) != user_id or request.get("status") not in state.ACTIVE_REQUEST_STATUSES:
            continue
        if request.get("status") == state.ACTIVATION_PENDING:
            continue
        if kinds is not None and str(request.get("kind") or "") not in kinds:
            continue
        if exclude_request_id is not None and int(request.get("id", 0) or 0) == exclude_request_id:
            continue
        updated = dict(request)
        updated.update(
            {
                "status": "cancelled",
                "decision_reason": reason,
                "updated_at": state.now_iso(),
                "claimed_by_id": None,
                "claimed_at": None,
            }
        )
        config.service_requests[key] = updated
        cancelled += 1
    return cancelled


def finalize_trial(
    config: UserData,
    request: dict[str, Any],
    actor: dict[str, Any],
    connection_url: str | None,
) -> dict[str, Any]:
    if not is_admin_meta(actor):
        raise ValueError("admin_required")
    user_id = int(request.get("user_id", 0) or 0)
    current = config.authorized_users.get(str(user_id))
    if not isinstance(current, dict):
        raise ValueError("user_missing")
    payment_pending = state.activation_in_progress(config.service_requests, user_id)
    if payment_pending or managed(current) or not user_changes_available(current):
        raise ValueError("panel_unavailable")
    if current.get("role") == "admin" or current.get("service_tier") != "basic":
        raise ValueError("tier_changed")
    if current.get("trial_issued_at"):
        raise ValueError("already_issued")
    try:
        duration_hours = int(request.get("trial_duration_hours") or DEFAULT_TRIAL_DURATION_HOURS)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("invalid_trial_duration") from exc
    if not MIN_CUSTOM_TRIAL_DURATION_HOURS <= duration_hours <= MAX_CUSTOM_TRIAL_DURATION_HOURS:
        raise ValueError("invalid_trial_duration")
    if duration_hours != DEFAULT_TRIAL_DURATION_HOURS and not is_owner_meta(actor):
        raise ValueError("duration_forbidden")
    normalized_url = str(connection_url or "").strip()
    if not normalized_url or not is_valid_connection_url(normalized_url):
        raise ValueError("connection_missing")
    previous_url = str(current.get(CONNECTION_URL_KEY) or "").strip()
    if previous_url and normalized_url == previous_url:
        raise ValueError("connection_not_fresh")
    issued_at = state.now()
    trial_end = state.parse_datetime(request.get("target_end_at")) or issued_at + timedelta(hours=duration_hours)
    if not issued_at < trial_end <= issued_at + timedelta(hours=duration_hours):
        raise ValueError("invalid_target")
    updated = dict(current)
    updated[CONNECTION_URL_KEY] = normalized_url
    updated["subscription_updated_at"] = issued_at.isoformat()
    updated["subscription_updated_by_id"] = actor.get("user_id")
    updated["subscription_updated_by_name"] = staff_public_signature(actor)
    updated["trial_issued_at"] = issued_at.isoformat()
    updated["trial_end_at"] = trial_end.isoformat()
    updated["trial_duration_hours"] = duration_hours
    updated["trial_issued_by_id"] = actor.get("user_id")
    updated["trial_issued_by_name"] = staff_public_signature(actor)
    updated = UserData._normalize_user(updated)
    config.authorized_users[str(user_id)] = updated
    finished = dict(request)
    finished.update(
        {
            "status": "approved",
            "reviewed_by_id": actor.get("user_id"),
            "reviewed_at": issued_at.isoformat(),
            "updated_at": issued_at.isoformat(),
            "target_end_at": trial_end.isoformat(),
            "trial_duration_hours": duration_hours,
            "claimed_by_id": None,
            "claimed_at": None,
        }
    )
    config.service_requests[str(request["id"])] = finished
    queue_message(
        config,
        recipient_ids=[user_id],
        kind="trial_approved",
        text=(
            "🧪 <b>Тестовый доступ одобрен</b>\n\n"
            "Для вашей учётной записи подготовлена персональная ссылка подключения. "
            "Тест не меняет базовый уровень доступа в боте.\n\n"
            f"Тест действует до: <code>{html_escape(state.datetime_text(trial_end.isoformat()))}</code> "
            f"({duration_hours} ч)."
        ),
    )
    enqueue_user_outbox(
        config,
        make_outbox_event(
            kind="trial_connection",
            recipient_ids=[user_id],
            payload=connection_outbox_payload(updated),
        ),
    )
    append_audit_entry(
        config,
        action="trial_approved",
        actor_meta=actor,
        target_user_id=user_id,
        details={"request_id": request.get("id"), "duration_hours": duration_hours},
    )
    return updated


def finalize_payment(
    config: UserData,
    request: dict[str, Any],
    actor: dict[str, Any],
    *,
    connection_url: str | None = None,
) -> dict[str, Any]:
    if not is_owner_meta(actor):
        raise ValueError("owner_required")
    current = config.authorized_users.get(str(request.get("user_id")))
    if current and uses_panel(current):
        raise ValueError("panel_required")
    return _activate_payment(config, request, actor, connection_url=connection_url)


def activate_confirmed_payment(config: UserData, request: dict[str, Any], target: datetime, *, send_link: bool) -> None:
    if request.get("status") != state.ACTIVATION_PENDING or not request.get("payment_confirmed_at"):
        raise ValueError("payment_confirmation_required")
    _activate_payment(config, request, None, confirmed_end=target, send_link=send_link)


def _activate_payment(
    config: UserData,
    request: dict[str, Any],
    actor: dict[str, Any] | None,
    *,
    connection_url: str | None = None,
    confirmed_end: datetime | None = None,
    send_link: bool = False,
) -> dict[str, Any]:
    user_id = int(request.get("user_id", 0) or 0)
    current = config.authorized_users.get(str(user_id))
    if not isinstance(current, dict):
        raise ValueError("user_missing")
    if is_billing_exempt_meta(current):
        raise ValueError("billing_exempt")
    target = confirmed_end or state.parse_datetime(request.get("target_end_at"))
    if target is None or target <= state.now():
        raise ValueError("invalid_target")
    updated = dict(current)
    if connection_url and actor is not None:
        updated[CONNECTION_URL_KEY] = connection_url
        updated["subscription_updated_at"] = state.now_iso()
        updated["subscription_updated_by_id"] = actor.get("user_id")
        updated["subscription_updated_by_name"] = staff_public_signature(actor)
    if not is_valid_connection_url(updated.get(CONNECTION_URL_KEY)):
        raise ValueError("connection_missing")
    timestamp = state.now_iso()
    actor_id = actor.get("user_id") if actor else request.get("reviewed_by_id")
    actor_name = staff_public_signature(actor, allow_alias=False) if actor else request["payment_confirmed_by_name"]
    updated.update(
        {
            "service_tier": "subscriber",
            "is_paid": True,
            "paid_at": request.get("payment_confirmed_at") or timestamp,
            "payment_confirmed_by_id": actor_id,
            "payment_confirmed_by_name": actor_name,
            "subscription_end_at": current["subscription_end_at"] if confirmed_end else target.isoformat(),
            "payment_auto_reminders": {},
            "service_tier_updated_at": timestamp,
            "service_tier_updated_by_id": actor_id,
            "service_tier_updated_by_name": actor_name,
        }
    )
    updated = UserData._normalize_user(updated)
    config.authorized_users[str(user_id)] = updated
    _cancel_pending_expiry_notices(config, user_id)
    finished = dict(request)
    if confirmed_end is not None:
        finished["activation_end_at"] = updated["subscription_end_at"]
        finished.pop("remnawave_operation", None)
    finished.update(
        {
            "status": "approved",
            "reviewed_by_id": actor_id,
            "reviewed_at": request.get("payment_confirmed_at") or timestamp,
            "updated_at": timestamp,
            "claimed_by_id": None,
            "claimed_at": None,
        }
    )
    config.service_requests[str(request["id"])] = finished
    cancel_active_requests(
        config,
        user_id=user_id,
        reason="payment_activated",
        exclude_request_id=int(request.get("id", 0) or 0),
        kinds={"trial"} if confirmed_end else None,
    )
    queue_message(
        config,
        recipient_ids=[user_id],
        kind="payment_approved",
        text=(
            "✅ <b>Доступ к сервису активирован</b>\n\n"
            "Оплата подтверждена. Для вашей учётной записи открыт полный доступ к функциям сервиса.\n\n"
            f"Доступ оплачен до: <code>{html_escape(state.datetime_text(target.isoformat()))}</code>"
        ),
    )
    if connection_url or send_link:
        enqueue_user_outbox(
            config,
            make_outbox_event(
                kind="remnawave_link" if send_link else "payment_connection",
                recipient_ids=[user_id],
                payload=message_payload("Персональная ссылка готова.")
                if send_link
                else connection_outbox_payload(updated),
            ),
        )
    append_audit_entry(
        config,
        action="remnawave_payment_activated" if confirmed_end else "payment_confirmed",
        actor_meta=actor,
        target_user_id=user_id,
        details={"request_id": request.get("id"), "target_end_at": target.isoformat()},
    )
    return updated


def _cancel_pending_expiry_notices(config: UserData, user_id: int) -> None:
    """Withdraw obsolete expiry notices in the payment activation transaction."""
    uid_text = str(user_id)
    for event_id, event in list(config.outbox.items()):
        if event.get("kind") != "subscription_expired":
            continue
        recipients = event.get("recipients") or {}
        recipient = recipients.get(uid_text)
        if not isinstance(recipient, dict) or recipient.get("status") not in {"pending", "dead_letter"}:
            continue
        recipients.pop(uid_text)
        if not recipients:
            config.outbox.pop(event_id, None)


__all__ = [
    "approved_admin_ids",
    "cancel_active_requests",
    "create_request",
    "finalize_payment",
    "finalize_trial",
    "find_active_request",
    "owner_meta_from_config",
    "queue_message",
]
