"""Poll current Zabbix problems and queue durable alerts for administrators."""

from __future__ import annotations

import time
from typing import Any

from telegram.ext import ContextTypes

from ..config import ZABBIX_API_TOKEN, ZABBIX_API_URL, logger
from ..constants import OUTBOX_KIND_SERVER_PROBLEM
from ..messaging.audience import staff_for
from ..messaging.incident_delivery import endpoint_key
from ..messaging.payloads import message_payload
from ..storage import (
    ImportantData,
    enqueue_important_outbox,
    make_outbox_event,
    update_important_data,
    zabbix_alerts_snapshot,
)
from .incidents import Recoveries, eligible, recovery_candidates, sync_incidents
from .status.views import problem_notice
from .zabbix import Host, Problem, ZabbixClient, ZabbixError

_last_poll: int | None = None
_failed_polls = 0


def _log_poll(endpoint: str, hosts: tuple[Host, ...], problems: tuple[Problem, ...], started: float) -> None:
    global _last_poll, _failed_polls
    # Keep only a change detector, never host names, technical titles or comments.
    signature = hash(
        (
            endpoint,
            frozenset(h.id for h in hosts),
            frozenset((p.host_id, p.event_id, p.severity, p.acknowledged, p.suppressed) for p in problems),
        )
    )
    if _failed_polls:
        message = "Monitoring connection restored"
    elif _last_poll is None:
        message = "Monitoring initialized"
    elif _last_poll != signature:
        message = "Monitoring state changed"
    else:
        message = "Monitoring state unchanged"
    log = logger.info if _failed_polls or _last_poll != signature else logger.debug
    log(
        message,
        extra={
            "action": "zabbix_poll",
            "hosts": len(hosts),
            "problems": len({p.event_id for p in problems if not p.suppressed}),
            "duration_ms": round((time.monotonic() - started) * 1000),
            "failed": _failed_polls,
        },
    )
    _last_poll, _failed_polls = signature, 0


def _retained_ids(state: dict[str, Any], endpoint: str, open_ids: set[str]) -> set[str]:
    prior = state.get("queued_event_ids")
    if state.get("endpoint") != endpoint or not isinstance(prior, list):
        return set()
    return {event_id for event_id in prior if isinstance(event_id, str) and event_id in open_ids}


def _queue_new_problems(
    data: ImportantData,
    endpoint: str,
    hosts: tuple[Host, ...],
    problems: tuple[Problem, ...],
    open_ids: set[str],
    recoveries: Recoveries,
) -> None:
    queued_ids = _retained_ids(data.zabbix_alerts, endpoint, open_ids)
    new_problems: dict[str, list[Problem]] = {}
    for problem in problems:
        if not problem.suppressed and problem.event_id not in queued_ids:
            new_problems.setdefault(problem.event_id, []).append(problem)

    if new_problems:
        by_severity: dict[int, list[int]] = {}
        hosts_by_id = {host.id: host for host in hosts}
        for event_id, members in new_problems.items():
            severity = members[0].severity
            details = {"severity": severity, "endpoint": endpoint}
            if severity not in by_severity:
                by_severity[severity] = staff_for(OUTBOX_KIND_SERVER_PROBLEM, details)
            recipients = by_severity[severity]
            queued_ids.add(event_id)
            if not recipients:
                continue
            affected = tuple(hosts_by_id[host_id] for host_id in sorted({problem.host_id for problem in members}))
            enqueue_important_outbox(
                data,
                make_outbox_event(
                    kind=OUTBOX_KIND_SERVER_PROBLEM,
                    recipient_ids=recipients,
                    completion=details,
                    payload=message_payload(
                        problem_notice(members[0], affected),
                        parse_mode=None,
                        reply_markup=[[{"text": "⚠️ Проблемы", "callback_data": "status:alert:issues"}]],
                    ),
                ),
            )

    data.zabbix_alerts.update(endpoint=endpoint, queued_event_ids=sorted(queued_ids))
    sync_incidents(data, endpoint, hosts, problems, recoveries, int(time.time()))


async def zabbix_problem_alerts_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    global _failed_polls
    started = time.monotonic()
    endpoint = endpoint_key()
    recoveries: Recoveries = {}
    try:
        async with ZabbixClient(ZABBIX_API_URL, ZABBIX_API_TOKEN) as client:
            hosts = await client.hosts()
            if not hosts:
                raise ZabbixError("No monitored hosts visible in Zabbix")
            problems = await client.problems(hosts, staff=True)
            open_ids = {problem.event_id for problem in problems}
            state = zabbix_alerts_snapshot()
            candidates = recovery_candidates(state, endpoint, open_ids)
            if candidates:
                try:
                    recoveries = await client.recoveries(candidates, hosts)
                except ZabbixError as error:
                    logger.warning("Zabbix recovery lookup failed: %s", error)
    except ZabbixError as error:
        _failed_polls += 1
        logger.warning(
            "Monitoring poll failed (%s)",
            error,
            extra={
                "action": "zabbix_alert_poll_failed",
                "attempts": _failed_polls,
                "duration_ms": round((time.monotonic() - started) * 1000),
            },
        )
        return

    _log_poll(endpoint, hosts, problems, started)
    queued = _retained_ids(state, endpoint, open_ids)
    if (
        state.get("endpoint") == endpoint
        and state.get("queued_event_ids") == sorted(queued)
        and not state.get("incidents")
        and all(problem.suppressed or (problem.event_id in queued and not eligible(problem)) for problem in problems)
    ):
        return
    await update_important_data(lambda data: _queue_new_problems(data, endpoint, hosts, problems, open_ids, recoveries))
