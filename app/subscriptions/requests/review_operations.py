"""Atomic staff decisions for active subscription requests."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from ...remnawave.account_state import managed, user_changes_available, uses_panel
from ...remnawave.queue import confirms_calendar_period, enqueue_payment
from ...storage import UserData, append_audit_entry
from ...users.staff import is_active_admin_meta, is_billing_exempt_meta, is_owner_meta
from ..connections import has_connection
from ..policy import (
    DEFAULT_TRIAL_DURATION_HOURS,
    MAX_CUSTOM_TRIAL_DURATION_HOURS,
    MIN_CUSTOM_TRIAL_DURATION_HOURS,
    PLAN_MONTHS,
    standard_price,
)
from . import state
from .operations import (
    cancel_active_requests,
    finalize_payment,
    queue_message,
)
from .views import payment_markup, payment_message, payment_profile_ready, payment_target

RequestResult = tuple[str, dict[str, Any] | None]


def approve_trial(
    config: UserData,
    *,
    request_id: int,
    actor: dict[str, Any],
    duration_hours: int = DEFAULT_TRIAL_DURATION_HOURS,
) -> RequestResult:
    actor = config.authorized_users.get(str(actor.get("user_id")), {})
    request = config.service_requests.get(str(request_id))
    if not isinstance(request, dict) or request.get("kind") != "trial":
        return "missing", None
    if request.get("status") not in {"pending", "claimed", "awaiting_link"}:
        return "stale", request
    if request.get("claimed_by_id") not in (None, actor.get("user_id")):
        return "claimed", request
    if not is_active_admin_meta(actor):
        return "admin_required", request
    try:
        duration_hours = int(duration_hours)
    except (TypeError, ValueError, OverflowError):
        return "invalid_duration", request
    if not MIN_CUSTOM_TRIAL_DURATION_HOURS <= duration_hours <= MAX_CUSTOM_TRIAL_DURATION_HOURS:
        return "invalid_duration", request
    if not is_owner_meta(actor) and duration_hours != DEFAULT_TRIAL_DURATION_HOURS:
        return "duration_forbidden", request
    user_id = int(request.get("user_id", 0) or 0)
    current = config.authorized_users.get(str(user_id))
    if not isinstance(current, dict):
        return "missing", request
    if managed(current) or not user_changes_available(current):
        return "panel_unavailable", request
    if current.get("role") == "admin" or current.get("service_tier") != "basic":
        cancel_active_requests(
            config,
            user_id=user_id,
            reason="service_tier_changed",
            kinds={"trial"},
        )
        return "tier_changed", request
    if current.get("trial_issued_at"):
        return "already_issued", request
    target_end = state.now() + timedelta(hours=duration_hours)
    prepared = {
        **request,
        "trial_duration_hours": duration_hours,
        "target_end_at": target_end.isoformat(),
        "updated_at": state.now_iso(),
    }
    updated = dict(prepared)
    updated.update(
        {
            "status": "awaiting_link",
            "resume_status": "pending",
            "claimed_by_id": actor.get("user_id"),
            "claimed_at": state.now_iso(),
            "updated_at": state.now_iso(),
        }
    )
    config.service_requests[str(request_id)] = updated
    return "need_link", updated


def send_requisites(
    config: UserData,
    *,
    request_id: int,
    actor: dict[str, Any],
) -> RequestResult:
    actor = config.authorized_users.get(str(actor.get("user_id")), {})
    if not is_active_admin_meta(actor):
        return "admin_required", None
    request = config.service_requests.get(str(request_id))
    if not isinstance(request, dict) or request.get("kind") != "purchase":
        return "missing", None
    if request.get("status") == "requisites_sent":
        return "already_sent", request
    if request.get("status") != "pending":
        return "stale", request
    user_id = int(request.get("user_id", 0) or 0)
    current = config.authorized_users.get(str(user_id))
    if not isinstance(current, dict):
        return "missing", request
    if is_billing_exempt_meta(current) or current.get("service_tier") != "basic":
        cancel_active_requests(
            config,
            user_id=user_id,
            reason="service_tier_changed",
            kinds={"purchase"},
        )
        return "tier_changed", request
    if not user_changes_available(current):
        return "panel_unavailable", request
    calendar_period = confirms_calendar_period(request)
    target = state.parse_datetime(request.get("target_end_at"))
    if not calendar_period and (target is None or target <= state.now()):
        if request.get("custom_terms"):
            return "invalid_target", request
        target = payment_target(config.product_settings)
    if (not calendar_period and target is None) or not payment_profile_ready(config.product_settings):
        return "not_configured", request
    updated = dict(request)
    updated.setdefault("amount_rub", standard_price(config.product_settings))
    updated.setdefault("period_months", PLAN_MONTHS)
    updated.update(
        {
            "status": "requisites_sent",
            "target_end_at": target.isoformat() if target else None,
            "updated_at": state.now_iso(),
            "reviewed_by_id": actor.get("user_id"),
            "reviewed_at": state.now_iso(),
        }
    )
    config.service_requests[str(request_id)] = updated
    queue_message(
        config,
        recipient_ids=[int(updated.get("user_id", 0) or 0)],
        kind="payment_requisites",
        text=payment_message(config.product_settings, updated),
        reply_markup=payment_markup(request_id),
        parse_mode=None,
    )
    return "sent", updated


def reject_request(
    config: UserData,
    *,
    request_id: int,
    actor: dict[str, Any],
) -> str:
    actor = config.authorized_users.get(str(actor.get("user_id")), {})
    if not is_active_admin_meta(actor):
        return "admin_required"
    request = config.service_requests.get(str(request_id))
    if (
        not isinstance(request, dict)
        or request.get("status") not in state.ACTIVE_REQUEST_STATUSES
        or request.get("status") == state.ACTIVATION_PENDING
    ):
        return "stale"
    if request.get("status") == "awaiting_link" and request.get("claimed_by_id") not in (
        None,
        actor.get("user_id"),
    ):
        return "claimed"
    if request.get("status") == "payment_reported" and not is_owner_meta(actor):
        return "owner_only"
    updated = dict(request)
    updated.update(
        {
            "status": "rejected",
            "updated_at": state.now_iso(),
            "reviewed_at": state.now_iso(),
            "reviewed_by_id": actor.get("user_id"),
            "claimed_by_id": None,
            "claimed_at": None,
        }
    )
    config.service_requests[str(request_id)] = updated
    text = {
        "trial": "❌ Запрос тестового доступа отклонён.",
        "purchase": ("❌ Заявка на покупку подписки отклонена. При необходимости создайте тикет в поддержку."),
        "renewal": ("❌ Запрос на продление подписки отклонён. При необходимости создайте тикет в поддержку."),
    }.get(str(request.get("kind") or ""), "❌ Заявка отклонена.")
    user_id = int(request.get("user_id", 0) or 0)
    queue_message(
        config,
        recipient_ids=[user_id],
        kind="service_request_rejected",
        text=text,
    )
    append_audit_entry(
        config,
        action="service_request_rejected",
        actor_meta=actor,
        target_user_id=user_id,
        details={"request_id": request_id, "kind": request.get("kind")},
    )
    return "rejected"


def reset_unconfirmed_payment(
    config: UserData,
    *,
    request_id: int,
    actor: dict[str, Any],
) -> str:
    actor = config.authorized_users.get(str(actor.get("user_id")), {})
    if not is_active_admin_meta(actor) or not is_owner_meta(actor):
        return "owner_only"
    request = config.service_requests.get(str(request_id))
    if not isinstance(request, dict) or request.get("status") != "payment_reported":
        return "stale"
    updated = dict(request)
    updated.update(
        {
            "status": "requisites_sent",
            "updated_at": state.now_iso(),
            "payment_reported_at": None,
            "reviewed_by_id": actor.get("user_id"),
            "reviewed_at": state.now_iso(),
        }
    )
    config.service_requests[str(request_id)] = updated
    queue_message(
        config,
        recipient_ids=[int(request.get("user_id", 0) or 0)],
        kind="payment_not_found",
        text=(
            "🔎 <b>Платёж пока не найден</b>\n\n"
            "Проверьте реквизиты и статус перевода. После поступления платежа "
            "нажмите кнопку ещё раз. Если возникли вопросы, создайте тикет."
        ),
        reply_markup=payment_markup(request_id),
    )
    return "reset"


def confirm_payment(
    config: UserData,
    *,
    request_id: int,
    actor: dict[str, Any],
) -> RequestResult:
    actor = config.authorized_users.get(str(actor.get("user_id")), {})
    if not is_active_admin_meta(actor) or not is_owner_meta(actor):
        return "owner_only", None
    request = config.service_requests.get(str(request_id))
    if not isinstance(request, dict) or request.get("kind") not in {"purchase", "renewal"}:
        return "missing", None
    current = config.authorized_users.get(str(request.get("user_id")))
    if current and (
        uses_panel(current) or request.get("remnawave_period") or request.get("status") == state.ACTIVATION_PENDING
    ):
        outcome = enqueue_payment(config, request, int(actor.get("user_id") or 0))
        return outcome, config.service_requests.get(str(request_id))
    if request.get("status") == "awaiting_link":
        if int(request.get("claimed_by_id", 0) or 0) != int(actor.get("user_id", 0) or 0):
            return "claimed", request
        refreshed = dict(request)
        refreshed.update({"claimed_at": state.now_iso(), "updated_at": state.now_iso()})
        config.service_requests[str(request_id)] = refreshed
        return "need_link", refreshed
    if request.get("status") != "payment_reported":
        return "stale", request
    if not isinstance(current, dict):
        return "missing", request
    target = state.parse_datetime(request.get("target_end_at"))
    if target is None or target <= state.now():
        return "invalid_target", request
    if has_connection(current):
        finalize_payment(config, request, actor)
        return "completed", request
    updated = dict(request)
    updated.update(
        {
            "status": "awaiting_link",
            "resume_status": "payment_reported",
            "claimed_by_id": actor.get("user_id"),
            "claimed_at": state.now_iso(),
            "updated_at": state.now_iso(),
        }
    )
    config.service_requests[str(request_id)] = updated
    return "need_link", updated


__all__ = [
    "approve_trial",
    "confirm_payment",
    "reject_request",
    "reset_unconfirmed_payment",
    "send_requisites",
]
