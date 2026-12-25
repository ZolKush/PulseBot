"""Durable operation intents committed with the original subscription request."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from ..config import SETTINGS
from ..storage import UserData, append_audit_entry, matching_records, next_service_request_id
from ..subscriptions.requests import state
from ..users.staff import is_billing_exempt_meta, staff_public_signature
from .access import OwnerRequired, owner
from .account_state import RESERVED_USERNAME, cache_of, previously_issued
from .migration import BindingConflict

PENDING = state.ACTIVATION_PENDING
MANUAL = state.REMNAWAVE_SETUP
OPERATION = "remnawave_operation"
MAX_ATTEMPTS = 7


def _intent(source: str, *, fixed_end: str | None, username: str | None) -> dict[str, Any]:
    return {
        "source": source,
        "username": username,
        "fixed_end": fixed_end,
        "created_at": time.time(),
        "attempts": 0,
        "due": 0,
    }


def confirms_calendar_period(request: dict[str, Any]) -> bool:
    return bool(request.get("remnawave_period") and not request.get("explicit_end_at"))


def enqueue_payment(
    config: UserData,
    request: dict[str, Any],
    actor_id: int,
    *,
    exact_date: bool = False,
) -> str:
    try:
        actor = owner(actor_id, config)
    except OwnerRequired:
        return "owner_only"
    key = str(request["id"])
    current = config.service_requests.get(key)
    if current is None or current.get("kind") not in {"purchase", "renewal"}:
        return "missing"
    if current.get("status") == PENDING:
        return "queued"
    if current.get("status") != "payment_reported" and not (
        current.get("status") == "awaiting_link" and current.get("resume_status") == "payment_reported"
    ):
        return "stale"
    uid = int(current["user_id"])
    meta = config.authorized_users.get(str(uid))
    if not meta or is_billing_exempt_meta(meta):
        return "missing"
    timestamp = state.now_iso()
    source = (
        hashlib.sha256(SETTINGS.REMNAWAVE_BASE_URL.encode()).hexdigest()
        if SETTINGS.REMNAWAVE_BASE_URL
        else str(cache_of(meta).get("source") or "")
    )
    fixed_end = None
    if exact_date or not confirms_calendar_period(current):
        fixed_end = str(current.get("target_end_at") or "")
    config.service_requests[key] = {
        **current,
        "status": PENDING,
        "payment_confirmed_at": timestamp,
        "payment_confirmed_by_name": staff_public_signature(actor, allow_alias=False),
        "reviewed_by_id": actor_id,
        "reviewed_at": timestamp,
        "updated_at": timestamp,
        "claimed_at": None,
        "claimed_by_id": None,
        OPERATION: _intent(source, fixed_end=fixed_end, username=meta.get(RESERVED_USERNAME)),
    }
    append_audit_entry(
        config, action="payment_confirmed", actor_meta=actor, target_user_id=uid, details={"request_id": int(key)}
    )
    return "queued"


def enqueue_manual(config: UserData, actor_id: int, uid: int, end: datetime, source: str) -> int:
    owner(actor_id, config)
    local = config.authorized_users.get(str(uid))
    if not local or local.get("access_state") != "approved" or is_billing_exempt_meta(local):
        raise BindingConflict("local_missing")
    if previously_issued(local) or any(row["user_id"] == uid for row in pending_requests(config.service_requests)):
        raise BindingConflict("existing_subscription")
    if end <= state.now():
        raise BindingConflict("fixed_end_past")
    username = local.get(RESERVED_USERNAME)
    if not username:
        raise BindingConflict("username_required")
    key = next_service_request_id(config)
    timestamp = state.now_iso()
    config.service_requests[str(key)] = {
        "id": key,
        "kind": MANUAL,
        "status": PENDING,
        "user_id": uid,
        "target_end_at": end.isoformat(),
        "reviewed_by_id": actor_id,
        "created_at": timestamp,
        "updated_at": timestamp,
        OPERATION: _intent(source, fixed_end=end.isoformat(), username=username),
    }
    return key


def pending_requests(requests: Mapping[str, dict[str, Any]]) -> list[dict[str, Any]]:
    pending = [row for _, row in matching_records(requests, "status", PENDING) if isinstance(row.get(OPERATION), dict)]
    return sorted(pending, key=lambda row: (row[OPERATION]["created_at"], row["id"]))


def username_in_use(
    users: Mapping[str, dict[str, Any]], requests: Mapping[str, dict[str, Any]], uid: int, username: str
) -> bool:
    folded = username.casefold()
    return any(
        key != str(uid)
        and any(str(meta.get(field) or "").casefold() == folded for field in (RESERVED_USERNAME, "subscription_name"))
        for key, meta in users.items()
    ) or any(
        row["user_id"] != uid and str(row[OPERATION].get("username") or "").casefold() == folded
        for row in pending_requests(requests)
    )


def save_operation(config: UserData, request_id: int, operation: dict[str, Any]) -> None:
    row = config.service_requests.get(str(request_id))
    if row is None or row.get("status") != PENDING:
        raise BindingConflict("operation_missing")
    config.service_requests[str(request_id)] = {**row, OPERATION: operation}
