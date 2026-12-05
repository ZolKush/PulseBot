"""Use the existing active OWNER role for operator actions."""

from __future__ import annotations

from typing import Any

from ..storage import UserData, get_user_meta_copy
from ..users.staff import is_active_admin_meta, is_owner_meta


class OwnerRequired(Exception):
    pass


def owner(actor_id: int, config: UserData | None = None) -> dict[str, Any]:
    meta = get_user_meta_copy(actor_id) if config is None else config.authorized_users.get(str(actor_id))
    if not meta or not is_owner_meta(meta) or not is_active_admin_meta(meta):
        raise OwnerRequired
    return meta
