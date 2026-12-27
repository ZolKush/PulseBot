"""Application storage API backed by the local SQLite database.

Importing this module performs no filesystem I/O. The launcher calls
``initialize_storage`` only after it owns the process-wide instance lock.
"""

from __future__ import annotations

from pathlib import Path

from .config import DATA_DIR
from .persistence.aggregates import ImportantData, UpdateAborted, UserData
from .persistence.captcha import CaptchaResult
from .persistence.drafts import matching_records
from .persistence.facade import StorageFacade, StorageNotInitializedError
from .persistence.operations import (
    append_audit_entry,
    enqueue_important_outbox,
    enqueue_user_outbox,
    make_outbox_event,
    next_service_request_id,
    suppress_user_outbox_recipient,
)

_FACADE = StorageFacade()


def initialize_storage(
    data_dir: Path | str = DATA_DIR, *, create: bool = False, captcha_enabled: bool | None = None
) -> int:
    """Open SQLite and let its transaction journal recover interrupted writes.

    Production must leave ``create`` false: an absent database is a deployment
    error and must be handled by the explicit migration CLI. Tests may create
    a fresh empty layout in an isolated temporary directory. Only bot startup
    declares whether CAPTCHA is active. Offline maintenance leaves its state alone.
    """

    return _FACADE.initialize(data_dir, create=create, captcha_enabled=captcha_enabled)


async def captcha_allowed(user_id: int) -> bool:
    return await _FACADE.captcha().allowed(user_id)


async def captcha_session(user_id: int) -> str:
    return await _FACADE.captcha().session(user_id)


async def captcha_claim(user_id: int, session: str, token: str) -> bool:
    return await _FACADE.captcha().claim(user_id, session, token)


async def captcha_finish(user_id: int, session: str, token: str, *, success: bool) -> bool:
    return await _FACADE.captcha().finish(user_id, session, token, success=success)


async def captcha_cleanup() -> None:
    await _FACADE.captcha().cleanup()


zabbix_alerts_snapshot = _FACADE.zabbix_alerts
get_incident_copy = _FACADE.incident
assigned_tickets = _FACADE.assigned_tickets
lifecycle_candidates = _FACADE.lifecycle_candidates
review_message_targets = _FACADE.review_message_targets
update_review_message = _FACADE.update_review_message
update_user_data = _FACADE.update_user_data
update_important_data = _FACADE.update_important_data
get_user_meta_copy = _FACADE.user_meta
authorized_users_snapshot = _FACADE.authorized_users
get_service_request_copy = _FACADE.service_request
service_requests_snapshot = _FACADE.service_requests
product_settings_snapshot = _FACADE.product_settings
get_user_audit_entries = _FACADE.user_audit_entries
get_active_maintenance = _FACADE.active_maintenance
get_scheduled_maintenance = _FACADE.scheduled_maintenance
get_ticket_copy = _FACADE.ticket
user_page = _FACADE.user_page
request_page = _FACADE.request_page
ticket_page = _FACADE.ticket_page
ticket_quota_inputs = _FACADE.ticket_quota_inputs
ticket_creations_snapshot = _FACADE.ticket_creations
get_user_open_tickets = _FACADE.user_open_tickets
get_admin_name_by_id = _FACADE.admin_name
get_captcha_status = _FACADE.captcha_status
captcha_passes_snapshot = _FACADE.captcha_passes
outbox_snapshot = _FACADE.outbox
due_outbox = _FACADE.due_outbox
retire_outbox = _FACADE.retire_outbox
get_outbox_delivery = _FACADE.delivery
update_outbox_recipient = _FACADE.update_recipient
mutate_user_meta = _FACADE.mutate_user_meta
mutate_outbox_event = _FACADE.mutate_outbox


__all__ = [
    "matching_records",
    "zabbix_alerts_snapshot",
    "get_incident_copy",
    "assigned_tickets",
    "lifecycle_candidates",
    "review_message_targets",
    "update_review_message",
    "CaptchaResult",
    "ImportantData",
    "StorageNotInitializedError",
    "UpdateAborted",
    "UserData",
    "append_audit_entry",
    "authorized_users_snapshot",
    "captcha_allowed",
    "captcha_claim",
    "captcha_cleanup",
    "captcha_finish",
    "captcha_passes_snapshot",
    "captcha_session",
    "enqueue_important_outbox",
    "enqueue_user_outbox",
    "get_active_maintenance",
    "get_admin_name_by_id",
    "user_page",
    "request_page",
    "ticket_page",
    "get_captcha_status",
    "get_scheduled_maintenance",
    "get_ticket_copy",
    "get_user_audit_entries",
    "get_user_meta_copy",
    "get_user_open_tickets",
    "initialize_storage",
    "make_outbox_event",
    "mutate_outbox_event",
    "mutate_user_meta",
    "next_service_request_id",
    "outbox_snapshot",
    "due_outbox",
    "retire_outbox",
    "get_outbox_delivery",
    "update_outbox_recipient",
    "product_settings_snapshot",
    "get_service_request_copy",
    "service_requests_snapshot",
    "suppress_user_outbox_recipient",
    "ticket_creations_snapshot",
    "ticket_quota_inputs",
    "update_important_data",
    "update_user_data",
]
