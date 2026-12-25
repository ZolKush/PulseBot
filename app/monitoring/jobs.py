"""Poll current Zabbix problems and queue durable alerts for administrators."""

from __future__ import annotations

import hashlib
from typing import Any

from telegram.ext import ContextTypes

from ..bot.guards import authorized_ids
from ..config import ZABBIX_API_TOKEN, ZABBIX_API_URL, logger
from ..constants import OUTBOX_KIND_SERVER_PROBLEM
from ..messaging.payloads import message_payload
from ..storage import (
    ImportantData,
    enqueue_important_outbox,
    make_outbox_event,
    update_important_data,
    zabbix_alerts_snapshot,
)
from .status.views import problem_notice
from .zabbix import Host, Problem, ZabbixClient, ZabbixError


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
) -> None:
    queued_ids = _retained_ids(data.zabbix_alerts, endpoint, open_ids)
    new_problems: dict[str, list[Problem]] = {}
    for problem in problems:
        if not problem.suppressed and problem.event_id not in queued_ids:
            new_problems.setdefault(problem.event_id, []).append(problem)

    if new_problems and (recipients := authorized_ids(role_filter="admin")):
        hosts_by_id = {host.id: host for host in hosts}
        for event_id, members in new_problems.items():
            affected = tuple(hosts_by_id[host_id] for host_id in sorted({problem.host_id for problem in members}))
            enqueue_important_outbox(
                data,
                make_outbox_event(
                    kind=OUTBOX_KIND_SERVER_PROBLEM,
                    recipient_ids=recipients,
                    payload=message_payload(
                        problem_notice(members[0], affected),
                        parse_mode=None,
                        reply_markup=[[{"text": "⚠️ Проблемы", "callback_data": "status:alert:issues"}]],
                    ),
                ),
            )
            queued_ids.add(event_id)

    data.zabbix_alerts = {"endpoint": endpoint, "queued_event_ids": sorted(queued_ids)}


async def zabbix_problem_alerts_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        async with ZabbixClient(ZABBIX_API_URL, ZABBIX_API_TOKEN) as client:
            hosts = await client.hosts()
            if not hosts:
                raise ZabbixError("No monitored hosts visible in Zabbix")
            problems = await client.problems(hosts, staff=True)
    except ZabbixError as error:
        logger.warning("Zabbix alert polling failed: %s", error, extra={"action": "zabbix_alert_poll_failed"})
        return

    endpoint = hashlib.sha256(ZABBIX_API_URL.encode()).hexdigest()
    state = zabbix_alerts_snapshot()
    open_ids = {problem.event_id for problem in problems}
    queued = _retained_ids(state, endpoint, open_ids)
    if state == {"endpoint": endpoint, "queued_event_ids": sorted(queued)} and all(
        problem.suppressed or problem.event_id in queued for problem in problems
    ):
        return
    # Recheck the recorded IDs and staff in the transaction if anything changed.
    await update_important_data(lambda data: _queue_new_problems(data, endpoint, hosts, problems, open_ids))
