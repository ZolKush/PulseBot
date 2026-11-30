"""Per-user changes made from the staff access screen."""

from __future__ import annotations

from typing import Any

from ...storage import UserData, append_audit_entry
from ...users.staff import is_admin_meta, is_billing_exempt_meta, is_owner_meta
from ...users.validation import parse_monthly_ticket_limit
from ..policy import parse_price

ACCESS_SETTING_PARSERS = {
    "personal_price_rub": parse_price,
    "monthly_ticket_limit": parse_monthly_ticket_limit,
}


def access_setting_available(setting: str, target: dict[str, Any]) -> bool:
    if setting == "personal_price_rub":
        return not is_billing_exempt_meta(target)
    return setting == "monthly_ticket_limit" and not is_admin_meta(target)


def change_access_setting(
    config: UserData,
    *,
    actor_id: int,
    user_id: int,
    setting: str,
    value: object,
) -> str:
    actor = config.authorized_users.get(str(actor_id))
    if not actor or not is_owner_meta(actor) or actor.get("access_state") != "approved" or not actor.get("enabled"):
        return "forbidden"
    target = config.authorized_users.get(str(user_id))
    if target is None or not access_setting_available(setting, target):
        return "target_unavailable"
    if value is not None and (type(value) is not int or ACCESS_SETTING_PARSERS[setting](value) is None):
        return "invalid"
    old = target.get(setting)
    if old == value:
        return "unchanged"
    config.authorized_users[str(user_id)] = {**target, setting: value}
    append_audit_entry(
        config,
        action="personal_price_changed" if setting == "personal_price_rub" else "monthly_ticket_limit_changed",
        actor_meta=actor,
        target_user_id=user_id,
        details={"old": old, "new": value},
    )
    return "updated"
