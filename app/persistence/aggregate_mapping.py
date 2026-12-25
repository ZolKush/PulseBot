"""Loss-detecting mapping between application aggregates and logical repositories."""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Generic, TypeVar

from .aggregate_fields import (
    ACCESS_FIELDS,
    BILLING_FIELDS,
    HELP_FIELDS,
    KNOWN_USER_FIELDS,
    OUTBOX_ORIGIN_FIELD,
    OUTBOX_ORIGINS,
    PROFILE_FIELDS,
    SUBSCRIPTION_FIELDS,
)
from .aggregates import ImportantData, UserData
from .drafts import AuditDraft, Record, changed_keys
from .errors import SchemaError, StorageConflictError
from .layout import ZABBIX_ALERTS_KEY, ZABBIX_ALERTS_STORE
from .normalization import (
    normalize_audit_log,
    normalize_outbox,
    normalize_product_settings,
    normalize_service_requests,
)
from .patches import AuditAppend, StorePatch
from .snapshots import BackendSnapshot
from .unit_of_work import UnitOfWork


def user_data_from_uow(uow: UnitOfWork) -> UserData:
    profiles = uow.profiles.export()
    grants = uow.access.export()
    accounts = uow.subscriptions.export()
    users: dict[str, dict[str, Any]] = {}
    for user_id in sorted(set(profiles) | set(grants) | set(accounts)):
        profile = _object(profiles.get(user_id), f"users.profiles.{user_id}")
        grant = _object(grants.get(user_id), f"access.grants.{user_id}")
        account = _object(accounts.get(user_id), f"subscriptions.accounts.{user_id}")
        meta = {**profile, **grant, **account}
        try:
            numeric_id = int(user_id)
        except (TypeError, ValueError) as exc:
            raise SchemaError(f"invalid user store key: {user_id!r}") from exc
        declared_id = meta.get("user_id", numeric_id)
        if declared_id != numeric_id:
            raise SchemaError(f"user id mismatch in split stores: key={user_id}, value={declared_id!r}")
        meta["user_id"] = numeric_id
        meta["enabled"] = meta.get("access_state") == "approved"
        users[user_id] = UserData._normalize_user(meta)
    _ensure_single_owner(users)

    requests = uow.service_requests.export()
    settings = {
        **uow.billing_settings.export(),
        **uow.help_and_contacts.export(),
    }
    return UserData(
        authorized_users=users,
        outbox=_outbox_for_origin(uow.outbox.export(), "user"),
        request_seq=_initial_sequence(requests),
        service_requests=requests["items"],
        product_settings=normalize_product_settings(settings),
        audit_log=normalize_audit_log(uow.audit.export()),
    )


def important_data_from_uow(uow: UnitOfWork) -> ImportantData:
    tickets_store = uow.tickets.export()
    raw_messages = uow.ticket_messages.export()
    tickets: dict[str, Any] = {}
    for ticket_id, raw_ticket in tickets_store["items"].items():
        ticket = _object(raw_ticket, f"support.tickets.{ticket_id}")
        messages = raw_messages.get(ticket_id, [])
        if not isinstance(messages, list):
            raise SchemaError(f"support.ticket_messages.{ticket_id} must be an array")
        ticket["messages"] = messages
        tickets[ticket_id] = ticket
    orphan_messages = sorted(set(raw_messages) - set(tickets))
    if orphan_messages:
        raise SchemaError(f"orphan ticket message groups: {orphan_messages}")
    maintenance = uow.maintenance.export()
    zabbix_alerts = uow.node_status_cache.get(ZABBIX_ALERTS_KEY)
    return ImportantData(
        tickets_seq=_initial_sequence(tickets_store),
        tickets=tickets,
        maintenance=_object(maintenance.get("active"), "maintenance.state.active"),
        scheduled_maintenance=_object(maintenance.get("scheduled"), "maintenance.state.scheduled"),
        outbox=_outbox_for_origin(uow.outbox.export(), "important"),
        zabbix_alerts={} if zabbix_alerts is None else _object(zabbix_alerts, ZABBIX_ALERTS_KEY),
    )


A = TypeVar("A", UserData, ImportantData)


@dataclass
class Projection(Generic[A]):
    value: A
    stores: dict[str, Any] = field(default_factory=dict)
    keys: dict[str, list[str]] = field(default_factory=dict)


def _records(
    result: Projection[Any],
    section: str,
    current: Mapping[str, Record],
    previous: Mapping[str, Record],
    normalize: Callable[[dict[str, Record]], dict[str, Record]],
) -> dict[str, Record]:
    changed = changed_keys(current, previous)
    if not changed:
        return {}
    raw = {k: current[k] for k in changed if k in current}
    clean = normalize(raw)
    if clean.keys() != raw.keys():
        raise SchemaError(f"invalid {section} records")
    updates = {k: v for k, v in clean.items() if v != previous.get(k)}
    removed = {k for k in changed if k not in current and k in previous}
    if updates or removed:
        result.keys[section] = [*updates, *removed]
        merged = dict(previous)
        for key in removed:
            del merged[key]
        merged.update(updates)
        setattr(result.value, section, merged)
    return updates


def _apply_outbox(
    result: Projection[Any],
    current: UserData | ImportantData,
    previous: UserData | ImportantData,
    snapshot: BackendSnapshot,
) -> None:
    updates = _records(result, "outbox", current.outbox, previous.outbox, normalize_outbox)
    if not (keys := result.keys.get("outbox")):
        return
    origin = "user" if isinstance(current, UserData) else "important"
    stored = snapshot.stores["messaging.outbox"].data
    for key in keys:
        if key in stored and stored[key].get(OUTBOX_ORIGIN_FIELD) != origin:
            raise StorageConflictError(f"outbox event id collision between origins: {key}")
    result.stores["messaging.outbox"] = StorePatch(
        {key: {**event, OUTBOX_ORIGIN_FIELD: origin} for key, event in updates.items()}, set(keys) - updates.keys()
    )


def _normalize_users(records: dict[str, Record]) -> dict[str, Record]:
    normalized = {}
    for raw_key, raw_meta in records.items():
        if not isinstance(raw_meta, dict):
            raise SchemaError(f"authorized_users.{raw_key} must be an object")
        meta = UserData._normalize_user(copy.deepcopy(raw_meta))
        unknown = sorted(set(meta) - KNOWN_USER_FIELDS)
        if unknown:
            raise SchemaError(f"authorized_users.{raw_key} has fields without a split-store owner: {unknown}")
        try:
            user_id = int(meta.get("user_id", raw_key))
        except (TypeError, ValueError, OverflowError) as exc:
            raise SchemaError(f"authorized_users.{raw_key} has an invalid user_id") from exc
        if user_id <= 0 or str(user_id) != raw_key:
            raise SchemaError(f"authorized_users key/id mismatch for {raw_key!r}")
        normalized[raw_key] = meta
    return normalized


def _initial_sequence(store: dict[str, Any]) -> int:
    # Old layouts may contain records newer than their counter. Never reuse
    # their keys, and defer persisting the repaired counter until a real change.
    return max(store["next_id"], max((int(k) for k in store["items"] if k.isdecimal()), default=0))


def _sequence(value: int, prior: int, rows: Mapping[str, Any], changed: Mapping[str, Any]) -> int:
    try:
        # Only a lowered counter needs to check all existing IDs.
        seq = max(0, int(value or 0))
        return max(seq, max(map(int, rows if seq < prior else changed), default=0))
    except (TypeError, ValueError, OverflowError) as exc:
        raise SchemaError("invalid entity sequence") from exc


def _apply_audit(
    result: Projection[UserData], current: UserData, previous: UserData, snapshot: BackendSnapshot
) -> None:
    log = current.audit_log
    if isinstance(log, AuditDraft) and log.append_only:
        if not log.additions:
            return
        added = normalize_audit_log(log.additions)
        if len(added) != min(len(log.additions), 2000):
            raise SchemaError("audit update contains invalid records")
        result.value.audit_log = [*previous.audit_log, *added][-2000:]
        if snapshot.stores["audit.events"].data == previous.audit_log:
            result.stores["audit.events"] = AuditAppend(added)
            return
    else:
        entries = list(log)
        if entries == previous.audit_log:
            return
        audit = normalize_audit_log(entries)
        if len(audit) != min(len(entries), 2000):
            raise SchemaError("audit update contains invalid records")
        result.value.audit_log = audit
    result.stores["audit.events"] = result.value.audit_log


def apply_user_data(snapshot: BackendSnapshot, current: UserData, previous: UserData) -> Projection[UserData]:
    result = Projection(replace(previous))
    users = _records(result, "authorized_users", current.authorized_users, previous.authorized_users, _normalize_users)
    if keys := result.keys.get("authorized_users"):
        removed = set(keys) - users.keys()
        if any(meta.get("admin_level") == "owner" for meta in users.values()):
            _ensure_single_owner(result.value.authorized_users)
        for name, fields in (
            ("users.profiles", PROFILE_FIELDS),
            ("access.grants", ACCESS_FIELDS),
            ("subscriptions.accounts", SUBSCRIPTION_FIELDS),
        ):
            rows = {}
            for key, meta in users.items():
                values = _select(meta, fields)
                prior = previous.authorized_users.get(key)
                if prior is None or _select(prior, fields) != values:
                    rows[key] = values
            if rows or removed:
                result.stores[name] = StorePatch(rows, removed)
    requests = _records(
        result, "service_requests", current.service_requests, previous.service_requests, normalize_service_requests
    )
    if "service_requests" in result.keys or current.request_seq != previous.request_seq:
        seq = _sequence(current.request_seq, previous.request_seq, result.value.service_requests, requests)
        result.value.request_seq = seq
        result.stores["subscriptions.requests"] = StorePatch(
            requests, set(result.keys.get("service_requests", [])) - requests.keys(), seq
        )
    if current.product_settings != previous.product_settings:
        settings = normalize_product_settings(current.product_settings)
        result.value.product_settings = settings
        for name, fields in (
            ("subscriptions.billing_settings", BILLING_FIELDS),
            ("settings.help_and_contacts", HELP_FIELDS),
        ):
            if _select(settings, fields) != _select(previous.product_settings, fields):
                result.stores[name] = _select(settings, fields)
    _apply_audit(result, current, previous, snapshot)
    _apply_outbox(result, current, previous, snapshot)
    return result


def _normalize_tickets(rows: dict[str, Record]) -> dict[str, Record]:
    tickets = copy.deepcopy(rows)
    for ticket_id, record in tickets.items():
        ticket = _object(record, f"tickets.{ticket_id}")
        declared_id = ticket.get("id")
        if isinstance(declared_id, bool) or not isinstance(declared_id, int) or str(declared_id) != ticket_id:
            raise SchemaError(f"tickets.{ticket_id} id does not match its key")
        if not isinstance(ticket.setdefault("messages", []), list):
            raise SchemaError(f"tickets.{ticket_id}.messages must be an array")
    return tickets


def apply_important_data(
    snapshot: BackendSnapshot, current: ImportantData, previous: ImportantData
) -> Projection[ImportantData]:
    result = Projection(replace(previous))
    tickets = _records(result, "tickets", current.tickets, previous.tickets, _normalize_tickets)
    if "tickets" in result.keys or previous.tickets_seq != current.tickets_seq:
        removed = set(result.keys.get("tickets", [])) - tickets.keys()
        seq = _sequence(current.tickets_seq, previous.tickets_seq, result.value.tickets, tickets)
        result.value.tickets_seq = seq
        headers = {k: {field: v for field, v in row.items() if field != "messages"} for k, row in tickets.items()}
        result.stores["support.tickets"] = StorePatch(headers, removed, seq)
        histories = {
            k: row["messages"]
            for k, row in tickets.items()
            if k not in previous.tickets or previous.tickets[k]["messages"] != row["messages"]
        }
        if histories or removed:
            result.stores["support.ticket_messages"] = StorePatch(histories, removed)
    if current.maintenance != previous.maintenance or current.scheduled_maintenance != previous.scheduled_maintenance:
        result.value.maintenance = copy.deepcopy(_object(current.maintenance, "maintenance"))
        result.value.scheduled_maintenance = copy.deepcopy(
            _object(current.scheduled_maintenance, "scheduled_maintenance")
        )
        result.stores["maintenance.state"] = {
            "active": result.value.maintenance,
            "scheduled": result.value.scheduled_maintenance,
        }
    _apply_outbox(result, current, previous, snapshot)
    if current.zabbix_alerts != previous.zabbix_alerts:
        result.value.zabbix_alerts = copy.deepcopy(_object(current.zabbix_alerts, ZABBIX_ALERTS_KEY))
        result.stores[ZABBIX_ALERTS_STORE] = (
            {ZABBIX_ALERTS_KEY: result.value.zabbix_alerts} if current.zabbix_alerts else {}
        )
    return result


def _outbox_for_origin(raw: dict[str, Any], origin: str) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for event_id, raw_event in raw.items():
        event = _object(raw_event, f"messaging.outbox.{event_id}")
        event_origin = event.get(OUTBOX_ORIGIN_FIELD)
        if event_origin not in OUTBOX_ORIGINS:
            raise SchemaError(f"messaging.outbox.{event_id} has no valid origin")
        if event_origin == origin:
            result[event_id] = event.copy()
            del result[event_id][OUTBOX_ORIGIN_FIELD]
    return normalize_outbox(result)


def _select(source: dict[str, Any], fields: frozenset[str]) -> dict[str, Any]:
    return {key: source[key] for key in sorted(fields) if key in source}


def _object(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise SchemaError(f"{label} must be an object")
    return value


def _ensure_single_owner(users: Mapping[str, Any]) -> None:
    owners = sum(
        1
        for meta in users.values()
        if isinstance(meta, dict) and meta.get("role") == "admin" and meta.get("admin_level") == "owner"
    )
    if owners > 1:
        raise SchemaError("user state contains multiple service owners")


__all__ = [
    "apply_important_data",
    "apply_user_data",
    "important_data_from_uow",
    "user_data_from_uow",
]
