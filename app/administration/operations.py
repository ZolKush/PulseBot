from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from ..bot.guards import checked_staff
from ..runtime.dates import parse_iso_datetime
from ..storage import UserData, append_audit_entry, update_user_data
from ..subscriptions.policy import parse_price, standard_price
from ..users.staff import (
    STAFF_DISPLAY_TITLE,
    STAFF_TITLE_LABELS,
    can_edit_help_meta,
    is_owner_meta,
    staff_public_signature,
    staff_title_label,
)

PeriodKind = Literal["period_current", "period_next"]


async def change_staff_display_mode(*, user_id: int, mode: str) -> dict[str, Any]:
    def _change(data: UserData) -> dict[str, Any]:
        current = checked_staff(data.authorized_users.get(str(user_id)))
        old_mode = str(current.get("staff_display_mode") or STAFF_DISPLAY_TITLE)
        updated = UserData._normalize_user({**current, "staff_display_mode": mode})
        data.authorized_users[str(user_id)] = updated
        append_audit_entry(
            data,
            action="staff_display_mode_changed",
            actor_meta=updated,
            target_user_id=user_id,
            details={"old": old_mode, "new": updated.get("staff_display_mode")},
        )
        return updated

    return await update_user_data(_change)


async def change_staff_alias(*, user_id: int, alias: str | None) -> dict[str, Any]:
    def _change(data: UserData) -> dict[str, Any]:
        current = checked_staff(data.authorized_users.get(str(user_id)))
        mode = current.get("staff_display_mode") if alias else STAFF_DISPLAY_TITLE
        updated = UserData._normalize_user(
            {
                **current,
                "staff_alias": alias,
                "staff_display_mode": mode,
            }
        )
        data.authorized_users[str(user_id)] = updated
        append_audit_entry(
            data,
            action="staff_alias_changed",
            actor_meta=updated,
            target_user_id=user_id,
            details={"old": current.get("staff_alias"), "new": alias},
        )
        return updated

    return await update_user_data(_change)


async def change_support_email(
    *,
    actor: dict[str, Any],
    email: str | None,
) -> dict[str, Any]:
    def _change(data: UserData) -> dict[str, Any]:
        current_actor = checked_staff(data.authorized_users.get(str(actor.get("user_id"))), is_owner_meta)
        old = data.product_settings.get("support_email")
        data.product_settings["support_email"] = email
        append_audit_entry(
            data,
            action="support_email_changed",
            actor_meta=current_actor,
            details={"old": old or "-", "new": email or "-"},
        )
        return dict(data.product_settings)

    return await update_user_data(_change)


async def change_payment_message(
    *,
    actor: dict[str, Any],
    value: str,
) -> dict[str, Any]:
    def _change(data: UserData) -> dict[str, Any]:
        current_actor = checked_staff(data.authorized_users.get(str(actor.get("user_id"))), is_owner_meta)
        old = str(data.product_settings.get("payment_message") or "")
        data.product_settings["payment_message"] = value
        append_audit_entry(
            data,
            action="payment_message_changed",
            actor_meta=current_actor,
            details={"old_length": len(old), "new_length": len(value)},
        )
        return dict(data.product_settings)

    return await update_user_data(_change)


async def change_standard_price(*, actor: dict[str, Any], value: int) -> dict[str, Any]:
    amount = parse_price(value)
    if amount is None:
        raise ValueError("invalid_price")

    def _change(data: UserData) -> dict[str, Any]:
        current_actor = checked_staff(data.authorized_users.get(str(actor.get("user_id"))), is_owner_meta)
        old = standard_price(data.product_settings)
        data.product_settings["standard_price_rub"] = amount
        append_audit_entry(
            data,
            action="standard_price_changed",
            actor_meta=current_actor,
            details={"old": old, "new": amount},
        )
        return dict(data.product_settings)

    return await update_user_data(_change)


async def save_help_text(
    *,
    actor: dict[str, Any],
    value: str,
    changed_at: datetime,
) -> dict[str, Any]:
    def _save(data: UserData) -> dict[str, Any]:
        current_actor = checked_staff(data.authorized_users.get(str(actor.get("user_id"))), can_edit_help_meta)
        old = data.product_settings.get("help_text")
        data.product_settings.update(
            {
                "help_text": value,
                "help_updated_at": changed_at.isoformat(),
                "help_updated_by_id": current_actor.get("user_id"),
                "help_updated_by_name": staff_public_signature(current_actor, allow_alias=False),
            }
        )
        append_audit_entry(
            data,
            action="help_text_changed",
            actor_meta=current_actor,
            details={
                "old_length": len(str(old or "")),
                "new_length": len(value),
            },
        )
        return dict(data.product_settings)

    return await update_user_data(_save)


async def save_billing_period(
    *,
    actor: dict[str, Any],
    kind: PeriodKind,
    target: datetime,
) -> tuple[str, dict[str, Any]]:
    def _save(data: UserData) -> tuple[str, dict[str, Any]]:
        current_actor = checked_staff(data.authorized_users.get(str(actor.get("user_id"))), is_owner_meta)
        current = parse_iso_datetime(data.product_settings.get("current_period_end"))
        next_end = parse_iso_datetime(data.product_settings.get("next_period_end"))
        if kind == "period_current" and next_end and target >= next_end:
            return "order", dict(data.product_settings)
        if kind == "period_next" and current is None:
            return "missing_current", dict(data.product_settings)
        if kind == "period_next" and current and target <= current:
            return "order", dict(data.product_settings)
        key = "current_period_end" if kind == "period_current" else "next_period_end"
        old = data.product_settings.get(key)
        data.product_settings[key] = target.isoformat()
        data.product_settings["period_setup_reminder_for"] = None
        data.product_settings["period_missing_notice_for"] = None
        append_audit_entry(
            data,
            action=f"{key}_changed",
            actor_meta=current_actor,
            details={"old": old, "new": target.isoformat()},
        )
        return "updated", dict(data.product_settings)

    return await update_user_data(_save)


async def change_staff_title(
    *,
    actor: dict[str, Any],
    target_user_id: int,
    title_code: str,
) -> dict[str, Any] | None:
    def _change(data: UserData) -> dict[str, Any] | None:
        current_actor = checked_staff(data.authorized_users.get(str(actor.get("user_id"))), is_owner_meta)
        target = data.authorized_users.get(str(target_user_id))
        if not isinstance(target, dict) or target.get("role") != "admin" or is_owner_meta(target):
            return None
        old_title = staff_title_label(target)
        updated = UserData._normalize_user({**target, "staff_title": title_code})
        data.authorized_users[str(target_user_id)] = updated
        append_audit_entry(
            data,
            action="staff_title_changed",
            actor_meta=current_actor,
            target_user_id=target_user_id,
            details={"old": old_title, "new": STAFF_TITLE_LABELS[title_code]},
        )
        return updated

    return await update_user_data(_change)


__all__ = [
    "PeriodKind",
    "change_payment_message",
    "change_staff_alias",
    "change_staff_display_mode",
    "change_staff_title",
    "change_standard_price",
    "change_support_email",
    "save_billing_period",
    "save_help_text",
]
