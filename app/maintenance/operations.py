"""Atomic storage operations for maintenance workflows."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, cast

from ..bot.guards import checked_staff
from ..config import TZ
from ..storage import ImportantData, get_user_meta_copy, matching_records, update_important_data
from ..users.staff import can_manage_maintenance_meta
from .models import ScheduledMaintenance
from .notifications import enqueue_maintenance_notice, make_maintenance_notice_event
from .policy import scope_is_current
from .records import scheduled_to_active_record
from .views import maintenance_end_notice, maintenance_extend_notice, maintenance_scheduled_cancel_notice


def _discard_schedule_warnings(cfg: ImportantData, schedule_id: str) -> None:
    # Only one schedule can exist. Legacy warnings have no identity metadata;
    # these are also obsolete once the current schedule reaches a terminal state.
    for event_id, event in list(matching_records(cfg.outbox, "kind", "maintenance_schedule_warning")):
        completion = event.get("completion") or {}
        if not completion.get("schedule_id") or completion["schedule_id"] == schedule_id:
            cfg.outbox.pop(event_id, None)


def _discard_active_reminders(cfg: ImportantData, maintenance_id: str) -> None:
    reminder_kind = f"maintenance_admin_reminder_{maintenance_id}"
    for event_id, _ in list(matching_records(cfg.outbox, "kind", reminder_kind)):
        del cfg.outbox[event_id]


def _check_manager(author_id: object) -> None:
    meta = get_user_meta_copy(author_id) if isinstance(author_id, int) else None
    checked_staff(meta, can_manage_maintenance_meta)


async def start_maintenance(
    maintenance: Mapping[str, Any],
    *,
    expected_schedule_id: str,
    notice_event: dict[str, Any] | None,
) -> bool:
    if maintenance.get("indefinite") and (maintenance.get("urgency") != "urgent" or maintenance.get("expected_end")):
        return False
    if not scope_is_current(maintenance):
        return False

    def apply(cfg: ImportantData) -> bool:
        _check_manager(maintenance.get("author_id"))
        active = cfg.maintenance if isinstance(cfg.maintenance, dict) else {}
        if active.get("active"):
            return False
        current_schedule = cfg.scheduled_maintenance if isinstance(cfg.scheduled_maintenance, dict) else {}
        if str(current_schedule.get("id") or "") != expected_schedule_id:
            return False
        cfg.maintenance = dict(maintenance)
        # An immediate announcement supersedes the schedule atomically.
        cfg.scheduled_maintenance = {}
        _discard_schedule_warnings(cfg, expected_schedule_id)
        enqueue_maintenance_notice(cfg, notice_event)
        return True

    return await update_important_data(apply)


async def schedule_maintenance(scheduled: Mapping[str, Any]) -> bool:
    if not scope_is_current(scheduled):
        return False

    def apply(cfg: ImportantData) -> bool:
        _check_manager(scheduled.get("author_id"))
        active = cfg.maintenance if isinstance(cfg.maintenance, dict) else {}
        existing = cfg.scheduled_maintenance if isinstance(cfg.scheduled_maintenance, dict) else {}
        if active.get("active") or existing.get("id"):
            return False
        cfg.scheduled_maintenance = dict(scheduled)
        return True

    return await update_important_data(apply)


async def extend_maintenance(
    maintenance_id: object,
    *,
    duration_min: int,
    hours: int,
    minutes: int,
    author: str,
    author_id: int | None,
) -> tuple[dict[str, Any], int, int]:
    users_count = admins_count = 0

    def apply(cfg: ImportantData) -> dict[str, Any]:
        nonlocal users_count, admins_count
        _check_manager(author_id)
        current = cfg.maintenance if isinstance(cfg.maintenance, dict) else {}
        if not current.get("active"):
            raise RuntimeError("maintenance_not_active")
        if str(current.get("id")) != str(maintenance_id):
            raise RuntimeError("maintenance_changed")
        now = datetime.now(TZ)
        updated = dict(current)
        updated.pop("indefinite", None)
        updated.pop("overdue_reminded_for", None)
        updated["duration_min"] = duration_min
        updated["expected_end"] = (now + timedelta(minutes=duration_min)).isoformat()
        updated["updated_at"] = now.isoformat()
        cfg.maintenance = updated
        _discard_active_reminders(cfg, str(maintenance_id))
        event, users_count, admins_count = make_maintenance_notice_event(
            author_id=author_id,
            text=maintenance_extend_notice(updated, hours, minutes, author, first=bool(current.get("indefinite"))),
            urgency=str(updated.get("urgency") or "planned"),
            kind="maintenance_extended",
        )
        enqueue_maintenance_notice(cfg, event)
        return updated

    updated = await update_important_data(apply)
    return updated, users_count, admins_count


async def end_maintenance(
    maintenance_id: str,
    *,
    author: str,
    author_id: int | None,
    ended_at: datetime,
) -> tuple[dict[str, Any] | None, int, int]:
    users_count = admins_count = 0

    def apply(cfg: ImportantData) -> dict[str, Any] | None:
        nonlocal users_count, admins_count
        _check_manager(author_id)
        current = cfg.maintenance if isinstance(cfg.maintenance, dict) else {}
        if not current.get("active") or str(current.get("id") or "") != maintenance_id:
            return None
        previous = dict(current)
        event, users_count, admins_count = make_maintenance_notice_event(
            author_id=author_id,
            text=maintenance_end_notice(previous, author, ended_at=ended_at),
            kind="maintenance_ended",
            urgency=str(previous.get("urgency") or "planned"),
        )
        cfg.maintenance = {}
        _discard_active_reminders(cfg, maintenance_id)
        enqueue_maintenance_notice(cfg, event)
        return previous

    previous = await update_important_data(apply)
    return previous, users_count, admins_count


async def cancel_scheduled_maintenance(
    schedule_id: str,
    *,
    actor_id: int | None,
) -> tuple[dict[str, Any] | None, int, int, bool]:
    users_count = admins_count = 0
    queued_notice = False

    def apply(cfg: ImportantData) -> dict[str, Any] | None:
        nonlocal users_count, admins_count, queued_notice
        _check_manager(actor_id)
        current = cfg.scheduled_maintenance if isinstance(cfg.scheduled_maintenance, dict) else {}
        if str(current.get("id") or "") != schedule_id:
            return None
        previous = dict(current)
        announced = previous.get("announced_thresholds")
        already_warned = (
            bool(announced) or bool(previous.get("notified_start")) or bool(previous.get("notified_before"))
        )
        cfg.scheduled_maintenance = {}
        if already_warned:
            event, users_count, admins_count = make_maintenance_notice_event(
                author_id=actor_id,
                text=maintenance_scheduled_cancel_notice(previous),
                kind="maintenance_schedule_cancelled",
            )
            enqueue_maintenance_notice(cfg, event)
            queued_notice = event is not None
        _discard_schedule_warnings(cfg, schedule_id)
        return previous

    previous = await update_important_data(apply)
    return previous, users_count, admins_count, queued_notice


async def queue_active_reminder(
    maintenance_id: str,
    expected_end: str,
    checked_at: datetime,
    event: dict[str, Any] | None,
) -> bool:
    def apply(cfg: ImportantData) -> bool:
        current = cfg.maintenance if isinstance(cfg.maintenance, dict) else {}
        if not current.get("active") or str(current.get("id") or "") != maintenance_id:
            return False
        if str(current.get("expected_end") or "") != expected_end:
            return False
        try:
            deadline = datetime.fromisoformat(expected_end)
        except ValueError:
            return False
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=TZ)
        if checked_at <= deadline or current.get("overdue_reminded_for") == expected_end:
            return False
        cfg.maintenance = {**current, "overdue_reminded_for": expected_end}
        enqueue_maintenance_notice(cfg, event)
        return True

    return await update_important_data(apply)


async def clear_invalid_schedule(schedule_id: str) -> None:
    def apply(cfg: ImportantData) -> None:
        current = cfg.scheduled_maintenance if isinstance(cfg.scheduled_maintenance, dict) else {}
        if str(current.get("id") or "") == schedule_id:
            cfg.scheduled_maintenance = {}
            _discard_schedule_warnings(cfg, schedule_id)

    await update_important_data(apply)


async def expire_schedule(
    scheduled: dict[str, Any],
    notice_event: dict[str, Any] | None,
) -> bool:
    def apply(cfg: ImportantData) -> bool:
        current = cfg.scheduled_maintenance if isinstance(cfg.scheduled_maintenance, dict) else {}
        if str(current.get("id") or "") != str(scheduled.get("id") or ""):
            return False
        cfg.scheduled_maintenance = {}
        _discard_schedule_warnings(cfg, str(scheduled.get("id") or ""))
        enqueue_maintenance_notice(cfg, notice_event)
        return True

    return await update_important_data(apply)


async def mark_schedule_thresholds(
    scheduled: dict[str, Any],
    *,
    updated_notified: list[int],
    due: list[int],
    updated_at: datetime,
    notice_event: dict[str, Any] | None,
) -> dict[str, Any] | None:
    def apply(cfg: ImportantData) -> dict[str, Any] | None:
        current = dict(cfg.scheduled_maintenance or {})
        if str(current.get("id") or "") != str(scheduled.get("id") or ""):
            return None
        current["notified_thresholds"] = updated_notified
        announced_raw = current.get("announced_thresholds")
        announced = (
            [int(value) for value in announced_raw if isinstance(value, int)] if isinstance(announced_raw, list) else []
        )
        current["announced_thresholds"] = sorted(set(announced) | set(due))
        current.pop("notified_before", None)
        current["updated_at"] = updated_at.isoformat()
        cfg.scheduled_maintenance = current
        if notice_event is not None:
            notice_event["completion"].update(type="maintenance_schedule_warning", schedule_id=current["id"])
        enqueue_maintenance_notice(cfg, notice_event)
        return current

    return await update_important_data(apply)


async def activate_scheduled_maintenance(
    scheduled: dict[str, Any],
    notice_event: dict[str, Any] | None,
) -> dict[str, Any] | None:
    def apply(cfg: ImportantData) -> dict[str, Any] | None:
        current = dict(cfg.scheduled_maintenance or {})
        if not scope_is_current(current):
            return None
        if str(current.get("id") or "") != str(scheduled.get("id") or ""):
            return None
        existing = cfg.maintenance if isinstance(cfg.maintenance, dict) else {}
        if existing.get("active"):
            return None
        cfg.maintenance = dict(scheduled_to_active_record(cast(ScheduledMaintenance, current)))
        cfg.scheduled_maintenance = {}
        _discard_schedule_warnings(cfg, str(current.get("id") or ""))
        enqueue_maintenance_notice(cfg, notice_event)
        return dict(cfg.maintenance)

    return await update_important_data(apply)


__all__ = [
    "activate_scheduled_maintenance",
    "cancel_scheduled_maintenance",
    "clear_invalid_schedule",
    "end_maintenance",
    "expire_schedule",
    "extend_maintenance",
    "mark_schedule_thresholds",
    "queue_active_reminder",
    "schedule_maintenance",
    "start_maintenance",
]
