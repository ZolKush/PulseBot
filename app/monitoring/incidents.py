"""Persist proposals and operator decisions separately from regular Zabbix alert IDs."""

from __future__ import annotations

import hashlib
import time
from uuid import uuid4

from ..bot.guards import checked_staff
from ..bot.ui import clip_text
from ..messaging.audience import incident_targets, staff_for
from ..messaging.incident_delivery import endpoint_key
from ..messaging.payloads import message_payload
from ..storage import ImportantData, enqueue_important_outbox, get_user_meta_copy, make_outbox_event
from ..users.staff import can_manage_maintenance_meta
from .incident_views import Row, prompt, public_text
from .zabbix import Host, Problem

Recoveries = dict[str, tuple[str, int]]


def eligible(problem: Problem) -> bool:
    return problem.acknowledged and not problem.suppressed and problem.severity == 5


def _hosts(hosts: tuple[Host, ...], members: list[Problem]) -> dict[str, str]:
    ids = {p.host_id for p in members}
    return {h.id: clip_text(" ".join(h.name.split()), 120) for h in hosts if h.id in ids}


def _queue(data: ImportantData, row: Row, kind: str, targets: list[int], payload: Row) -> str:
    event = make_outbox_event(
        kind=kind,
        recipient_ids=targets,
        payload=payload,
        completion={"incident": row["key"], "endpoint": row["endpoint"]},
    )
    enqueue_important_outbox(data, event)
    return str(event["id"])


def _suggest(data: ImportantData, row: Row, only: set[int] | None = None) -> None:
    kind = "incident_offer" if row["state"] == "proposed" else "incident_recovery"
    ids = staff_for(kind, {})
    if only is not None:
        ids = [uid for uid in ids if uid in only]
    if ids:
        _queue(data, row, kind, ids, prompt(row))


def recovery_candidates(state: Row, endpoint: str, open_ids: set[str]) -> dict[str, str]:
    return {
        row["event_id"]: row["trigger_id"]
        for row in state.get("incidents", {}).values()
        if row["endpoint"] == endpoint
        and row["state"] in {"announced", "recovery_pending"}
        and row["event_id"] not in open_ids
    }


def repeated(row: Row, problems: tuple[Problem, ...]) -> bool:
    return any(p.trigger_id == row["trigger_id"] and p.event_id != row["event_id"] for p in problems)


def sync_incidents(
    data: ImportantData,
    endpoint: str,
    hosts: tuple[Host, ...],
    problems: tuple[Problem, ...],
    recoveries: Recoveries,
    now: int,
) -> None:
    records = data.zabbix_alerts.setdefault("incidents", {})
    grouped: dict[str, list[Problem]] = {}
    for problem in problems:
        grouped.setdefault(problem.event_id, []).append(problem)
    known = set()
    for key, row in list(records.items()):
        if row["endpoint"] != endpoint:
            continue
        event_id = row["event_id"]
        known.add(event_id)
        members = grouped.get(event_id)
        if row["state"] == "resolved":
            if now - row["resolved_at"] > 30 * 86400 and not members:
                del records[key]
            continue
        if row["state"] == "proposed":
            if not members:
                del records[key]
            else:
                row.update(eligible=eligible(members[0]), hosts=_hosts(hosts, members), name=members[0].name)
            continue
        if members or event_id not in recoveries:
            continue
        recovery, clock = recoveries[event_id]
        if not row["started_at"] <= clock <= now + 300:
            continue
        previous = row.get("recovery_id")
        recurring = repeated(row, problems)
        notify = not recurring and (previous != recovery or row.get("recurring", False))
        row.update(state="recovery_pending", recovered_at=clock, recovery_id=recovery, recurring=recurring)
        if recurring:
            continue
        due = {int(uid) for uid, deadline in row["reminders"].items() if deadline <= now}
        if notify:
            _suggest(data, row)
        elif due:
            _suggest(data, row, due)
        for uid in due:
            del row["reminders"][str(uid)]
    for event_id, members in grouped.items():
        first = members[0]
        if event_id in known or not eligible(first):
            continue
        key = uuid4().hex[:24]
        row = {
            "key": key,
            "event_id": event_id,
            "endpoint": endpoint,
            "trigger_id": first.trigger_id,
            "name": first.name,
            "state": "proposed",
            "hosts": _hosts(hosts, members),
            "eligible": True,
            "started_at": first.clock or now,
            "reminders": {},
        }
        records[key] = row
        _suggest(data, row)


def check_live(row: Row, hosts: tuple[Host, ...], problems: tuple[Problem, ...], recoveries: Recoveries) -> str:
    """An empty response or disabled trigger is never evidence of recovery."""
    members = [p for p in problems if p.event_id == row["event_id"]]
    if row["state"] == "proposed":
        if not members or not eligible(members[0]) or members[0].trigger_id != row["trigger_id"]:
            return "Событие больше не соответствует условиям объявления инцидента."
        if row["hosts"] != _hosts(hosts, members) or members[0].name != row["name"]:
            return "Состав серверов или название изменились. Откройте предложение после следующего опроса."
    elif row["state"] == "recovery_pending":
        if repeated(row, problems):
            return "⚠️ Проблема возникла повторно. Завершение временно недоступно."
        if members or recoveries.get(row["event_id"]) != (row["recovery_id"], row["recovered_at"]):
            return "Восстановление не подтверждено. Завершение отложено."
    return ""


def active(data: ImportantData, key: str, actor: int) -> Row | None:
    checked_staff(get_user_meta_copy(actor), can_manage_maintenance_meta)
    row = data.zabbix_alerts.get("incidents", {}).get(key)
    return row if row and row.get("endpoint") == endpoint_key() else None


def snooze(data: ImportantData, key: str, actor: int) -> bool:
    row = active(data, key, actor)
    if not row or row["state"] != "recovery_pending" or row.get("recurring"):
        return False
    row["reminders"][str(actor)] = int(time.time()) + 900
    return True


def publication(
    data: ImportantData, snapshot: Row, actor: int, template: str, confirmation: str = ""
) -> tuple[str, int, str]:
    """Build the exact preview again under the writer lock, then compare its recipient set."""
    row = active(data, snapshot["key"], actor)
    closing = template == "close"
    expected = "recovery_pending" if closing else "proposed"
    if not row or row != snapshot or row["state"] != expected or row.get("recurring") or not row.get("eligible"):
        return "Состояние инцидента изменилось. Обновите список.", 0, ""
    if template not in {"partial", "down", "close"}:
        raise ValueError("Invalid template")
    delivered = None
    kind = "incident_close" if closing else "incident_open"
    if closing:
        original = data.outbox.get(row["opening"])
        if not original or original["completion"].get("incident") != row["key"]:
            return "Не удалось проверить доставку первоначального объявления.", 0, ""
        delivered = {int(uid) for uid, receipt in original["recipients"].items() if receipt["status"] == "delivered"}
    targets = incident_targets(kind, row.get("author", actor), delivered)
    if not targets and not closing:
        return "Нет доступных получателей объявления.", 0, ""
    text = public_text(row, template)
    digest = hashlib.sha256(str((actor, row["key"], template, text, targets)).encode()).hexdigest()[:16]
    if confirmation != digest:
        return text, len(targets), digest
    if targets:
        outbox_id = _queue(
            data,
            row,
            kind,
            targets,
            message_payload(
                text, parse_mode=None, reply_markup=[[{"text": "🖥 Статус серверов", "callback_data": "menu:status"}]]
            ),
        )
    now = int(time.time())
    if closing:
        del data.outbox[row["opening"]]
        row.update(state="resolved", resolved_at=now, closed_by=actor, reminders={})
        return "✅ Инцидент завершён.", len(targets), ""
    row.update(state="announced", template=template, author=actor, announced_at=now, opening=outbox_id)
    return "📢 Инцидент объявлен.", len(targets), ""
