"""Shared request constants, time parsing, and transient PTB state."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from telegram import Update
from telegram.ext import ContextTypes

from ...bot.guards import get_user_id
from ...bot.ui import context_data, format_dt_human
from ...config import TZ
from ...runtime.dates import parse_input_datetime as parse_local
from ...runtime.dates import parse_iso_datetime
from ...storage import get_user_meta_copy, matching_records

PRODUCT_INPUT, PRODUCT_CONFIRM = range(2)
REQUEST_CLAIM_TIMEOUT = timedelta(minutes=15)
ACTIVATION_PENDING = "activation_pending"
REMNAWAVE_SETUP = "remnawave_setup"
ACTIVE_REQUEST_STATUSES = {
    "pending",
    "claimed",
    "awaiting_link",
    "requisites_sent",
    "payment_reported",
    ACTIVATION_PENDING,
}
ARCHIVED_REQUEST_STATUSES = {"approved", "rejected", "cancelled"}

CTX_ACTION = "product_input_action"
CTX_REQUEST_ID = "product_request_id"
CTX_TARGET_UID = "product_target_uid"
CTX_PENDING = "product_pending_change"


def now() -> datetime:
    return datetime.now(TZ)


def now_iso() -> str:
    return now().isoformat()


def parse_datetime(value: object) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    return parse_iso_datetime(raw) or parse_input_datetime(raw)


def parse_input_datetime(value: str) -> datetime | None:
    raw = " ".join(str(value or "").split())
    return parse_local(raw) or parse_local(raw, seconds=True)


def datetime_text(value: object) -> str:
    return format_dt_human(value, empty="не указана")


def activation_in_progress(requests: Mapping[str, dict[str, Any]], user_id: int) -> bool:
    return any(row.get("status") == ACTIVATION_PENDING for _, row in matching_records(requests, "user_id", user_id))


def actor_meta(update: Update) -> dict[str, Any] | None:
    user_id = get_user_id(update)
    return get_user_meta_copy(user_id) if user_id is not None else None


def clear_request_context(context: ContextTypes.DEFAULT_TYPE) -> None:
    data = context_data(context)
    for key in (CTX_ACTION, CTX_REQUEST_ID, CTX_TARGET_UID, CTX_PENDING):
        data.pop(key, None)


__all__ = [
    "ACTIVE_REQUEST_STATUSES",
    "ARCHIVED_REQUEST_STATUSES",
    "CTX_ACTION",
    "CTX_PENDING",
    "CTX_REQUEST_ID",
    "CTX_TARGET_UID",
    "PRODUCT_CONFIRM",
    "PRODUCT_INPUT",
    "REQUEST_CLAIM_TIMEOUT",
    "actor_meta",
    "clear_request_context",
    "context_data",
    "datetime_text",
    "now",
    "now_iso",
    "parse_datetime",
    "parse_input_datetime",
]
