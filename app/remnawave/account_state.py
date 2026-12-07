"""Project confirmed panel state onto the existing subscription account."""

from __future__ import annotations

import hashlib
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from ..config import SETTINGS
from .models import HwidSettings, PanelUser, utc_iso

RESERVED_USERNAME = "remnawave_reserved_username"
UNAVAILABLE_TEXT = "Операции с подпиской временно недоступны. Поддержка доступна из главного меню."


class Availability:
    """Only trusted application jobs publish readiness for new requests."""

    def __init__(self) -> None:
        self.ready = False
        self.checked_at = 0.0
        self.global_hwid: tuple[str, HwidSettings] | None = None

    def is_fresh(self) -> bool:
        return self.ready and time.monotonic() - self.checked_at <= SETTINGS.REMNAWAVE_SYNC_INTERVAL * 2


availability = Availability()


def managed(meta: dict[str, Any]) -> bool:
    return bool(meta.get("remnawave_id"))


def uses_panel(meta: dict[str, Any]) -> bool:
    return SETTINGS.REMNAWAVE_ENABLED or managed(meta)


def user_changes_available(meta: dict[str, Any]) -> bool:
    if not uses_panel(meta):
        return True
    return SETTINGS.REMNAWAVE_ENABLED and availability.is_fresh() and not meta.get("remnawave_issue")


def previously_issued(meta: dict[str, Any]) -> bool:
    return bool(
        managed(meta)
        or meta.get("connection_url")
        or meta.get("subscription_updated_at")
        or meta.get("paid_at")
        or meta.get("trial_issued_at")
        or (meta.get("is_paid") and meta.get("subscription_end_at"))
    )


def cache_of(meta: dict[str, Any]) -> dict[str, Any]:
    cache = meta.get("remnawave_cache")
    return cache if isinstance(cache, dict) else {}


def same_panel_account(meta: dict[str, Any], user: PanelUser, source: str) -> bool:
    cache = cache_of(meta)
    return (
        meta.get("remnawave_id") == user.id
        and cache.get("source") == source
        and cache.get("created_at") == utc_iso(user.created_at)
    )


def project(
    meta: dict[str, Any], user: PanelUser, count: int, source: str, *, keep_link: bool = False
) -> dict[str, Any]:
    digest = hashlib.sha256(user.subscription_url.encode()).hexdigest()
    cache = cache_of(meta)
    end = utc_iso(user.expires_at)
    updated = {
        **meta,
        "remnawave_id": user.id,
        "subscription_name": user.username,
        "subscription_end_at": end,
        "remnawave_issue": None,
        "remnawave_cache": {
            "source": source,
            "created_at": utc_iso(user.created_at),
            "url_digest": digest,
            "short_uuid": user.short_uuid,
            "status": user.status,
            "traffic_limit": user.traffic_limit,
            "traffic_strategy": user.traffic_strategy,
            "traffic_used": user.traffic.used_traffic,
            "hwid_limit": user.hwid_limit,
            "hwid_count": count,
        },
    }
    updated.pop(RESERVED_USERNAME, None)
    if managed(meta) and meta.get("subscription_end_at") != end:
        updated["remnawave_cache"]["deadline_seen_at"] = utc_iso(datetime.now(timezone.utc))
    elif cache.get("deadline_seen_at"):
        updated["remnawave_cache"]["deadline_seen_at"] = cache["deadline_seen_at"]
    if not keep_link and (cache.get("url_digest") != digest or not updated.get("connection_url")):
        updated["connection_url"] = user.subscription_url
    # The original trial deadline is historical. Display and enforce the panel
    # deadline for a linked account via subscription_end_at.
    return updated


def panel_status(meta: dict[str, Any]) -> str:
    return str(cache_of(meta).get("status") or "")


def renewal_due(meta: dict[str, Any], end: datetime | None, now: datetime) -> bool:
    if managed(meta) and panel_status(meta) == "EXPIRED":
        return True
    return end is not None and timedelta(0) <= end - now <= timedelta(days=3)


def may_deliver_link(meta: dict[str, Any]) -> bool:
    return not managed(meta) or (not meta.get("remnawave_issue") and panel_status(meta) == "ACTIVE")


def local_binding_version(meta: dict[str, Any]) -> tuple[object, ...]:
    return (
        meta.get("remnawave_id"),
        meta.get("connection_url"),
        meta.get("subscription_end_at"),
        meta.get("subscription_name"),
        meta.get("nickname"),
        meta.get("paid_at"),
        meta.get("trial_issued_at"),
    )
