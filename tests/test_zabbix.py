"""Zabbix API through Telegram status, notifications and scheduled maintenance."""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app import storage
from app.config import TZ
from app.maintenance import jobs, operations, records
from app.messaging.outbox import process_outbox
from app.monitoring import jobs as alerts
from app.monitoring.status import handlers, views
from app.monitoring.zabbix import ZabbixClient, ZabbixError
from app.persistence import SQLiteBackend
from tests.product_support import _admin, _callback_update, _user, seed_user


@pytest.fixture
def zabbix(monkeypatch):
    responses = {
        "host.get": [{"hostid": "42", "name": "Узел А"}],
        "problem.get": [
            {
                "eventid": "12345",
                "objectid": "25",
                "severity": "4",
                "acknowledged": "0",
                "suppressed": "0",
                "cause_eventid": None,
                "r_eventid": None,
                "name": "Private trigger",
                "acknowledges": [{"message": "Private comment"}],
            }
        ],
        "trigger.get": [
            {
                "triggerid": "25",
                "status": "0",
                "hosts": [{"hostid": "42", "status": "0"}],
                "items": [{"status": "0"}],
            }
        ],
        "item.get": [
            {
                "key_": "system.cpu.util",
                "name": "CPU",
                "units": "%",
                "lastvalue": "37",
                "lastclock": "1700000000",
                "state": "0",
            }
        ],
    }

    def respond(request):
        assert request.headers["Authorization"] == "Bearer test-token"
        rpc = json.loads(request.content)
        result = responses[rpc["method"]]
        if result is None:
            return httpx.Response(503)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": rpc["id"], "result": result})

    client = ZabbixClient(
        "https://zabbix.example.test/api_jsonrpc.php", "test-token", transport=httpx.MockTransport(respond)
    )
    monkeypatch.setattr(handlers, "ZabbixClient", lambda *_: client)
    monkeypatch.setattr(alerts, "ZabbixClient", lambda *_: client)
    return responses


@pytest.mark.asyncio
async def test_subscriber_sees_current_status_without_private_details(isolated_storage, zabbix):
    await seed_user(_user(2, service_tier="subscriber"))
    update, context = _callback_update(2, "menu:status")

    async def refresh():
        update.callback_query.edit_message_text.reset_mock()
        await handlers.cmd_health(update, context)
        return update.callback_query.edit_message_text.await_args.args[0]

    text = await refresh()
    assert "Узел А" in text and "Private" not in text
    zabbix["problem.get"] = []
    assert await refresh() == views.HEALTHY
    zabbix["problem.get"] = None
    assert await refresh() == views.UNAVAILABLE
    zabbix["problem.get"] = []
    zabbix["host.get"] = []
    assert await refresh() == views.UNAVAILABLE


@pytest.mark.asyncio
async def test_server_metrics_are_available_only_to_staff(isolated_storage, zabbix, monkeypatch):
    clients = []
    client_type = httpx.AsyncClient

    def create_client(**kwargs):
        client = client_type(**kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(httpx, "AsyncClient", create_client)
    await seed_user(_admin(1))
    await seed_user(_user(2, service_tier="subscriber"))
    update, context = _callback_update(2, "status:host:42")
    await handlers.status_host_cb(update, context)
    update.callback_query.edit_message_text.assert_not_awaited()
    update, context = _callback_update(1, "status:host:42")
    await handlers.status_host_cb(update, context)
    text = update.callback_query.edit_message_text.await_args.args[0]
    assert len(clients) == 1 and clients[0].is_closed
    assert "Узел А" in text and "Private trigger" in text and "37" in text


@pytest.mark.asyncio
async def test_admin_alert_is_delivered_once_across_restart(isolated_storage, zabbix):
    backend = SQLiteBackend(isolated_storage)
    with backend.unit_of_work() as uow:
        uow.node_status_cache.put("legacy", {"status": "up"})
        uow.commit()
    await seed_user(_admin(1))
    await seed_user(_user(2))
    await alerts.zabbix_problem_alerts_job(None)
    bot = AsyncMock()
    assert await process_outbox(bot) == 1
    assert bot.send_message.await_args.kwargs["chat_id"] == 1
    storage.initialize_storage(isolated_storage)
    await alerts.zabbix_problem_alerts_job(None)
    assert storage.outbox_snapshot() == []
    with backend.unit_of_work() as uow:
        assert uow.node_status_cache.get("legacy") == {"status": "up"}


@pytest.mark.asyncio
async def test_schedule_waits_for_zabbix_before_activation(isolated_storage, monkeypatch):
    now = datetime.now(TZ)
    schedule = records.build_scheduled_maintenance_record(
        "z42", now - timedelta(minutes=1), now + timedelta(hours=1), 1, "Admin", label="Узел А"
    )
    await seed_user(_admin(1, admin_level="owner"))
    assert await operations.schedule_maintenance(schedule)
    inventory = AsyncMock(side_effect=[ZabbixError("timeout"), {"z42": "Узел А"}])
    monkeypatch.setattr(jobs, "server_items", inventory)

    await jobs.maint_schedule_tick(SimpleNamespace())
    assert storage.get_scheduled_maintenance()["id"] == schedule["id"]
    assert storage.get_active_maintenance() is None
    await jobs.maint_schedule_tick(SimpleNamespace())
    assert storage.get_scheduled_maintenance() is None
    assert storage.get_active_maintenance()["scope_label"] == "Узел А"
