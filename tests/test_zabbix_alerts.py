"""Background Zabbix alerts use the staff inventory and durable delivery queue."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app import storage
from app.messaging.outbox import process_outbox
from app.monitoring import jobs
from app.monitoring.status import handlers, views
from app.monitoring.zabbix import Host, Problem, ZabbixError
from app.persistence.sqlite_backend import SQLiteBackend
from tests.product_support import _admin, _callback_names, _callback_update, _user

FIRST = Host("42", "Сервер A")
SECOND = Host("43", "Сервер B")
ISSUE = Problem(FIRST.id, "100", 4, False, name="Сервис <проверка> недоступен")


@pytest.fixture
def zabbix(monkeypatch):
    client = SimpleNamespace(hosts=AsyncMock(return_value=(FIRST, SECOND)), problems=AsyncMock(return_value=(ISSUE,)))
    monkeypatch.setattr(jobs, "ZabbixClient", Mock(return_value=client))
    return client


@pytest.mark.asyncio
async def test_new_alerts_go_to_enabled_admins_and_use_one_message_per_event(isolated_storage, zabbix):
    await storage.upsert_user_meta(1, _admin(1))
    await storage.upsert_user_meta(2, _user(2, service_tier="subscriber"))
    await storage.upsert_user_meta(3, {**_admin(3), "access_state": "blocked"})
    zabbix.problems.return_value = (
        ISSUE,
        replace(ISSUE, host_id=SECOND.id),
        replace(ISSUE, event_id="101", suppressed=True),
        replace(ISSUE, event_id="102", severity=1, source_host_name="Панель"),
    )

    await jobs.zabbix_problem_alerts_job(None)
    zabbix.problems.assert_awaited_once_with((FIRST, SECOND), staff=True)
    events = [event for _, event in storage.outbox_snapshot()]
    assert len(events) == 2
    assert all(set(event["recipients"]) == {"1"} for event in events)
    assert all(event["payload"]["parse_mode"] == "" for event in events)
    text = events[0]["payload"]["text"]
    assert ISSUE.name in text and FIRST.name in text and SECOND.name in text and "#100" in text
    assert "Панель" in events[1]["payload"]["text"]
    assert events[0]["payload"]["reply_markup"][0][0]["callback_data"] == "status:alert:issues"


@pytest.mark.asyncio
async def test_alert_state_survives_delivery_restart_and_unavailable_poll(isolated_storage, zabbix, monkeypatch):
    root = storage.storage_data_dir()
    backend = SQLiteBackend(root)
    with backend.unit_of_work() as uow:
        uow.node_status_cache.put("legacy-host", {"status": "up"})
        uow.commit()
    storage.initialize_storage(root)
    await storage.upsert_user_meta(1, _admin(1))
    await jobs.zabbix_problem_alerts_job(None)

    bot = SimpleNamespace(send_message=AsyncMock())
    assert await process_outbox(bot) == 1
    assert storage.outbox_snapshot() == []
    storage.initialize_storage(root)

    zabbix.problems.side_effect = [ZabbixError("Problem request failed"), (ISSUE,)]
    await jobs.zabbix_problem_alerts_job(None)
    zabbix.hosts.return_value = ()
    await jobs.zabbix_problem_alerts_job(None)
    zabbix.hosts.return_value = (FIRST, SECOND)
    await jobs.zabbix_problem_alerts_job(None)
    assert storage.outbox_snapshot() == []
    with backend.unit_of_work() as uow:
        assert uow.node_status_cache.get("legacy-host") == {"status": "up"}

    monkeypatch.setattr(jobs, "ZABBIX_API_URL", "https://other.invalid/api_jsonrpc.php")
    zabbix.problems.side_effect = None
    await jobs.zabbix_problem_alerts_job(None)
    assert len(storage.outbox_snapshot()) == 1


@pytest.mark.asyncio
async def test_alert_waits_for_eligible_recipients_and_unsuppressed_event(isolated_storage, zabbix):
    await jobs.zabbix_problem_alerts_job(None)
    assert storage.outbox_snapshot() == []

    await storage.upsert_user_meta(1, _admin(1))
    suppressed = replace(ISSUE, suppressed=True)
    zabbix.problems.side_effect = [(suppressed,), (ISSUE,), (suppressed,), (ISSUE,)]
    await jobs.zabbix_problem_alerts_job(None)
    assert storage.outbox_snapshot() == []
    for _ in range(3):
        await jobs.zabbix_problem_alerts_job(None)
    assert len(storage.outbox_snapshot()) == 1


@pytest.mark.asyncio
async def test_alert_delivery_checks_current_admin_access(isolated_storage, zabbix):
    await storage.upsert_user_meta(1, _admin(1))
    await storage.upsert_user_meta(2, _admin(2))
    await storage.upsert_user_meta(3, _admin(3))
    await jobs.zabbix_problem_alerts_job(None)
    await storage.upsert_user_meta(1, _user(1))
    await storage.upsert_user_meta(2, {**_admin(2), "access_state": "logged_out"})

    bot = SimpleNamespace(send_message=AsyncMock())
    assert await process_outbox(bot) == 3
    bot.send_message.assert_awaited_once()
    assert bot.send_message.call_args.kwargs["chat_id"] == 3
    assert storage.outbox_snapshot() == []


@pytest.mark.asyncio
async def test_admin_opens_alert_problems_in_new_panel(isolated_storage, zabbix, monkeypatch):
    await storage.upsert_user_meta(1, _admin(1))
    monkeypatch.setattr(handlers, "ZabbixClient", Mock(return_value=zabbix))
    zabbix.problems.side_effect = ZabbixError("problem request failed")
    update, context = _callback_update(1, "status:alert:issues")
    update.effective_message.chat_id = 1
    update.effective_message.message_id = 10

    await handlers.status_alert_issues_cb(update, context)

    update.callback_query.edit_message_text.assert_not_awaited()
    call = update.effective_message.reply_text.await_args
    assert call.args == (views.UNAVAILABLE,)
    assert _callback_names(call.kwargs["reply_markup"]) == {"status:issues:0", "menu:home"}
    zabbix.problems.assert_awaited_once_with((FIRST, SECOND), staff=True)
