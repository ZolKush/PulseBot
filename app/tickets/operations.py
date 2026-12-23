"""Atomic ticket persistence operations and workflow invariants."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any, cast

from ..config import TZ
from ..storage import ImportantData, UpdateAborted, get_user_meta_copy, update_important_data
from .history import _now_iso
from .models import Ticket

TicketData = dict[str, Any]
TicketMutator = Callable[[TicketData], TicketData]
TicketOutboxBuilder = Callable[[ImportantData, TicketData], None]


class TicketFlowError(RuntimeError):
    pass


class TicketQuotaReached(TicketFlowError):
    def __init__(self, reset_at: datetime) -> None:
        super().__init__("monthly_ticket_quota_reached")
        self.reset_at = reset_at


def _safe_int(value: object) -> int:
    try:
        return int(cast(Any, value or 0))
    except (TypeError, ValueError):
        return 0


def _month_bounds(now: datetime) -> tuple[datetime, datetime]:
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    next_month = (
        month_start.replace(year=now.year + 1, month=1) if now.month == 12 else month_start.replace(month=now.month + 1)
    )
    return month_start, next_month


def _in_month(value: object, start: datetime, end: datetime) -> bool:
    timestamp = str(value or "").strip()
    if timestamp.endswith("Z"):
        timestamp = timestamp[:-1] + "+00:00"
    try:
        created_at = datetime.fromisoformat(timestamp)
    except ValueError:
        return False
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=start.tzinfo)
    return start <= created_at < end


def monthly_ticket_counts(creations: Iterable[tuple[object, object]], now: datetime) -> Counter[int]:
    start, end = _month_bounds(now)
    return Counter(_safe_int(uid) for uid, timestamp in creations if _in_month(timestamp, start, end))


def monthly_ticket_reset_at(
    tickets: dict[str, Any], *, user_id: int, limit: int | None, now: datetime
) -> datetime | None:
    if limit is None:
        return None
    month_start, next_month = _month_bounds(now)
    used = 0
    for ticket in tickets.values():
        if not isinstance(ticket, dict) or _safe_int(ticket.get("user_id")) != user_id:
            continue
        if _in_month(ticket.get("created_at"), month_start, next_month):
            used += 1
            if used >= limit:
                return next_month
    return None


def _ticket_can_user_reply(ticket: Ticket | TicketData, uid: int) -> bool:
    return (
        _safe_int(ticket.get("user_id")) == uid
        and str(ticket.get("status", "open")) != "closed"
        and bool(ticket.get("assignee_id"))
        and bool(ticket.get("user_reply_allowed", False))
    )


def _ticket_is_assignee(ticket: Ticket | TicketData, uid: int) -> bool:
    return _safe_int(ticket.get("assignee_id")) == uid


def _build_ticket_record(
    ticket_id: int,
    *,
    user_id: int,
    user_name: str,
    user_username: str | None,
    subject: str,
    urgency: str,
    text: str,
    attachment: dict[str, Any] | None = None,
    created_at: str | None = None,
) -> TicketData:
    now = created_at or _now_iso()
    initial_message: TicketData = {
        "ts": now,
        "sender_role": "user",
        "sender_id": user_id,
        "sender_name": user_name,
        "text": text,
        "kind": "initial",
    }
    if attachment:
        initial_message["attachment"] = dict(attachment)
    return {
        "id": ticket_id,
        "status": "open",
        "subject": subject,
        "urgency": urgency,
        "user_id": user_id,
        "user_name": user_name,
        "user_username": user_username or None,
        "assignee_id": None,
        "assignee_name": None,
        "assignee_signature_version": None,
        "created_at": now,
        "updated_at": now,
        "closed_at": None,
        "closed_by_id": None,
        "closed_by_name": None,
        "user_reply_allowed": False,
        "messages": [initial_message],
    }


async def _ticket_update(
    ticket_id: int,
    mutator: TicketMutator,
    outbox_builder: TicketOutboxBuilder | None = None,
) -> TicketData:
    flow_state: dict[str, str] = {}

    def apply_update(config: ImportantData) -> TicketData:
        tickets = dict(config.tickets or {})
        raw = tickets.get(str(ticket_id))
        if not isinstance(raw, dict):
            flow_state["error"] = "ticket_not_found"
            raise UpdateAborted()
        try:
            updated = mutator(dict(raw))
        except TicketFlowError as exc:
            flow_state["error"] = str(exc) or "ticket_error"
            raise UpdateAborted() from exc
        tickets[str(ticket_id)] = dict(updated)
        config.tickets = tickets
        if outbox_builder is not None:
            outbox_builder(config, dict(updated))
        return dict(updated)

    try:
        return await update_important_data(apply_update)
    except UpdateAborted:
        raise TicketFlowError(flow_state.get("error", "ticket_error")) from None


async def create_ticket(
    *,
    user_id: int,
    user_name: str,
    user_username: str | None,
    subject: str,
    urgency: str,
    text: str,
    attachment: dict[str, Any] | None,
    outbox_builder: TicketOutboxBuilder,
) -> TicketData:
    failure: TicketFlowError | None = None

    def create(config: ImportantData) -> TicketData:
        nonlocal failure
        # User and ticket writes share the storage façade lock for this callback.
        current = get_user_meta_copy(user_id)
        if not current or current.get("role") != "user" or current.get("access_state") != "approved":
            failure = TicketFlowError("access_denied")
            raise UpdateAborted()
        tickets = dict(config.tickets or {})
        for raw_ticket in tickets.values():
            if not isinstance(raw_ticket, dict):
                continue
            if _safe_int(raw_ticket.get("user_id")) == user_id and str(raw_ticket.get("status", "open")) != "closed":
                failure = TicketFlowError("open_ticket_exists")
                raise UpdateAborted()
        now = datetime.now(TZ)
        reset_at = monthly_ticket_reset_at(tickets, user_id=user_id, limit=current.get("monthly_ticket_limit"), now=now)
        if reset_at is not None:
            failure = TicketQuotaReached(reset_at)
            raise UpdateAborted()
        config.tickets_seq = max(int(config.tickets_seq or 0), 0) + 1
        created = _build_ticket_record(
            config.tickets_seq,
            user_id=user_id,
            user_name=user_name,
            user_username=user_username,
            subject=subject,
            urgency=urgency,
            text=text,
            attachment=attachment,
            created_at=now.isoformat(),
        )
        tickets[str(config.tickets_seq)] = created
        config.tickets = tickets
        outbox_builder(config, created)
        return created

    try:
        return await update_important_data(create)
    except UpdateAborted:
        raise (failure or TicketFlowError("creation_aborted")) from None


__all__ = ["TicketFlowError", "TicketQuotaReached", "create_ticket", "monthly_ticket_counts", "monthly_ticket_reset_at"]
