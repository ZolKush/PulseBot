"""Zabbix API through Telegram status, notifications and scheduled maintenance."""

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from telegram.error import TimedOut

from app import storage
from app.administration.notifications import change_preferences
from app.bot.text_limits import utf16_length
from app.config import TZ
from app.maintenance import flow, jobs, operations, records
from app.messaging.outbox import process_outbox
from app.monitoring import incident_handlers as inc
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
                "clock": "1700000000",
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
        if rpc["method"] == "event.get" and result:
            result = [event for event in result if event["eventid"] in rpc["params"]["eventids"]]
        if result is None:
            return httpx.Response(503)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": rpc["id"], "result": result})

    def factory(*args):
        return ZabbixClient(
            "https://zabbix.example.test/api_jsonrpc.php", "test-token", transport=httpx.MockTransport(respond)
        )

    for module in (handlers, alerts, inc):
        monkeypatch.setattr(module, "ZabbixClient", factory)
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
async def test_server_metrics_are_available_only_to_staff(isolated_storage, zabbix):
    await seed_user(_admin(1))
    await seed_user(_user(2, service_tier="subscriber"))
    update, context = _callback_update(2, "status:host:42")
    await handlers.status_host_cb(update, context)
    update.callback_query.edit_message_text.assert_not_awaited()
    update, context = _callback_update(1, "status:host:42")
    await handlers.status_host_cb(update, context)
    text = update.callback_query.edit_message_text.await_args.args[0]
    assert "Узел А" in text and "Private trigger" in text and "37" in text


@pytest.mark.asyncio
async def test_admin_alert_is_delivered_once_across_restart(isolated_storage, zabbix, monkeypatch, caplog):
    monkeypatch.setattr(alerts, "_last_poll", None)
    monkeypatch.setattr(alerts, "_failed_polls", 0)
    caplog.set_level("INFO", logger="maint-bot")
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
    assert caplog.text.count("Monitoring initialized") == 1
    assert "Monitoring state unchanged" not in caplog.text
    hosts = zabbix["host.get"]
    state = storage.zabbix_alerts_snapshot()
    zabbix["host.get"] = None
    await alerts.zabbix_problem_alerts_job(None)
    assert storage.zabbix_alerts_snapshot() == state
    zabbix["host.get"] = []
    await alerts.zabbix_problem_alerts_job(None)
    zabbix["host.get"] = hosts
    await alerts.zabbix_problem_alerts_job(None)
    assert "Monitoring poll failed" in caplog.text and "Monitoring connection restored" in caplog.text
    assert "Private trigger" not in caplog.text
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


def _events(kind):
    return [event for _, event in storage.outbox_snapshot() if event["kind"] == kind]


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [False, True])
async def test_incident_requires_both_manual_confirmations_even_after_restart(isolated_storage, zabbix, timeout):
    await seed_user(_admin(1, admin_level="owner"))
    await seed_user(_admin(2, staff_title="maintenance_engineer"))
    await seed_user(_admin(3))
    await seed_user(_user(4, service_tier="subscriber"))
    await seed_user(_user(5))
    await seed_user(_user(6, service_tier="unlimited_trial"))
    if timeout:
        await seed_user(_user(7, service_tier="subscriber"))
    problem = zabbix["problem.get"][0]
    await alerts.zabbix_problem_alerts_job(None)
    problem.update(severity="5")
    await alerts.zabbix_problem_alerts_job(None)
    problem.update(acknowledged="1", suppressed="1")
    await alerts.zabbix_problem_alerts_job(None)
    assert not _events("incident_offer")
    problem.update(suppressed="0")
    zabbix["host.get"].append({"hostid": "43", "name": "Узел Б"})
    zabbix["trigger.get"][0]["hosts"].append({"hostid": "43", "status": "0"})
    await alerts.zabbix_problem_alerts_job(None)
    await alerts.zabbix_problem_alerts_job(None)
    (offer,) = _events("incident_offer")
    assert set(offer["recipients"]) == {"1", "2"}
    key = offer["completion"]["incident"]
    assert "Узел Б" in offer["payload"]["text"]
    bot = AsyncMock()
    assert await process_outbox(bot) == 5
    update, context = _callback_update(3, f"inc:down:{key}")
    await inc.incident_cb(update, context)
    update.callback_query.edit_message_text.assert_not_awaited()
    text, markup = await inc._screen(1, "partial", key, "")
    assert "перебои" in text and "Private" not in text
    text, markup = await inc._screen(1, "down", key, "")
    assert "недоступны" in text and not _events("incident_open")
    button = markup.inline_keyboard[0][0].callback_data
    assert len(button.encode()) <= 64
    digest = button.split(":")[-1]
    await asyncio.gather(inc._screen(1, "down", key, digest), inc._screen(1, "down", key, digest))
    (opening,) = _events("incident_open")
    assert set(opening["recipients"]) == {"2", "3", "4", "6"} | ({"7"} if timeout else set())
    await change_preferences(3, 3, "off_opened")

    async def send(**kwargs):
        if kwargs["chat_id"] == 7:
            raise TimedOut()

    bot.send_message.side_effect = send
    await process_outbox(bot)
    storage.initialize_storage(isolated_storage)
    assert _events("incident_open")[0]["recipients"]["3"]["status"] == "terminal"
    if timeout:
        assert _events("incident_open")[0]["recipients"]["7"]["status"] == "pending"
    zabbix["problem.get"] = []
    for result in (None, []):
        zabbix["event.get"] = result
        await alerts.zabbix_problem_alerts_job(None)
        assert storage.get_incident_copy(key)["state"] == "announced"
    zabbix["event.get"] = [
        {"eventid": "12345", "objectid": "25", "value": "1", "r_eventid": "12346"},
        {"eventid": "12346", "objectid": "25", "value": "0", "clock": "1700002040"},
    ]
    zabbix["trigger.get"][0]["status"] = "1"
    await alerts.zabbix_problem_alerts_job(None)
    assert not _events("incident_recovery")
    zabbix["trigger.get"][0]["status"] = "0"
    await alerts.zabbix_problem_alerts_job(None)
    storage.initialize_storage(isolated_storage)
    await alerts.zabbix_problem_alerts_job(None)
    (recovery,) = _events("incident_recovery")
    assert set(recovery["recipients"]) == {"1", "2"} and "34 мин" in recovery["payload"]["text"]
    assert not _events("incident_close")
    if timeout:
        await storage.update_important_data(
            lambda data: data.outbox[opening["id"]]["recipients"]["7"].update(next_attempt_at="")
        )
    await process_outbox(bot)
    if timeout:
        assert _events("incident_open")[0]["recipients"]["7"]["status"] == "terminal"
        assert sum(c.kwargs["chat_id"] == 7 for c in bot.send_message.await_args_list) == 1
    await inc._screen(1, "later", key, "")
    storage.initialize_storage(isolated_storage)
    assert storage.get_incident_copy(key)["reminders"]["1"] > 0
    await storage.update_important_data(lambda data: data.zabbix_alerts["incidents"][key]["reminders"].update({"1": 1}))
    await alerts.zabbix_problem_alerts_job(None)
    assert list(_events("incident_recovery")[0]["recipients"]) == ["1"]
    await seed_user(_user(6, access_state="blocked"))
    text, markup = await inc._screen(1, "close", key, "")
    assert "34 мин" in text and "Private" not in text
    digest = markup.inline_keyboard[0][0].callback_data.split(":")[-1]
    zabbix["problem.get"] = [{**problem, "eventid": "12355"}]
    assert "повторно" in (await inc._screen(1, "close", key, digest))[0]
    assert not _events("incident_close")
    zabbix["problem.get"] = []
    _, second = await inc._screen(2, "close", key, "")
    second_digest = second.inline_keyboard[0][0].callback_data.split(":")[-1]
    await asyncio.gather(inc._screen(1, "close", key, digest), inc._screen(2, "close", key, second_digest))
    (closing,) = _events("incident_close")
    assert set(closing["recipients"]) == {"2", "4"}
    assert not _events("incident_open")
    assert storage.get_incident_copy(key)["state"] == "resolved"
    await process_outbox(bot)
    storage.initialize_storage(isolated_storage)
    await alerts.zabbix_problem_alerts_job(None)
    assert storage.outbox_snapshot() == []


@pytest.mark.asyncio
async def test_indefinite_maintenance_confirm_replacement_and_status(isolated_storage, zabbix):
    await seed_user(_admin(1, admin_level="owner"))
    await seed_user(_user(2, service_tier="subscriber"))
    now = datetime.now(TZ)
    plan = records.build_scheduled_maintenance_record(
        "all", now + timedelta(days=1), now + timedelta(days=2), 1, "Admin"
    )
    assert await operations.schedule_maintenance(plan)
    update, context = _callback_update(1, "maint:urgency:urgent")
    context.user_data.update(
        maint_mode="announce",
        maint_scope="z42",
        maint_scope_label="Узел А",
        maint_scope_fingerprint=records.scope_fingerprint("z42"),
        maint_base_scheduled_id=plan["id"],
    )
    await flow.maint_urgency(update, context)
    query = update.callback_query
    for step in ("indef", "replace"):
        assert not storage.get_active_maintenance()
        query.data = query.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        assert query.data.startswith(f"maint:{step}:")
        await flow.maint_duration(update, context)
    assert not storage.get_scheduled_maintenance()
    storage.initialize_storage(isolated_storage)
    record = storage.get_active_maintenance()
    assert record["indefinite"] and "expected_end" not in record
    assert "🚨" in _events("maintenance_started")[0]["payload"]["text"]
    await jobs.maint_restart_notify(None)
    assert len(storage.outbox_snapshot()) == 1
    update, context = _callback_update(2, "menu:status")
    for result, expected in [
        (zabbix["problem.get"], "🔴 🚨 🛠"),
        ([], "Серверов с проблемами: 0"),
        (None, views.UNAVAILABLE),
    ]:
        zabbix["problem.get"] = result
        await handlers.cmd_health(update, context)
        text = update.callback_query.edit_message_text.await_args.args[0]
        assert expected in text and "Срок окончания уточняется" in text and "Узел А" in text
    for expected in ("Установлен срок", "продлены"):
        updated, _, _ = await operations.extend_maintenance(
            record["id"], duration_min=30, hours=0, minutes=30, author="A", author_id=1
        )
        assert updated.get("expected_end") and not updated.get("indefinite")
        assert any(expected in item["payload"]["text"] for item in _events("maintenance_extended"))
    await operations.end_maintenance(record["id"], author="A", author_id=1, ended_at=now)
    assert not storage.get_active_maintenance()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["status:issues:", "status:hostissues:42:"])
async def test_staff_history_paginates_without_losing_comments(isolated_storage, zabbix, route):
    await seed_user(_admin(1))
    zabbix["problem.get"][0]["acknowledges"] = [
        {"message": "Старый\nтекст", "clock": 1700000001, "acknowledgeid": "1"},
        {"message": "💬" * 4800, "clock": 1700000002, "acknowledgeid": "2"},
        {"message": "  "},
        {"message": "Новый", "clock": 1700000002, "acknowledgeid": "3"},
    ]
    pages = []
    for number in range(10):
        update, ctx = _callback_update(1, route + str(number))
        handler = handlers.status_issues_cb if route == "status:issues:" else handlers.status_host_page_cb
        await handler(update, ctx)
        text = update.callback_query.edit_message_text.await_args.args[0]
        assert utf16_length(text) <= 4096 and "Private trigger" in text
        pages.append(text)
        if "Старый" in text:
            break
    assert "Новый" in pages[0] and "Старый\nтекст" in pages[-1]
    assert "Продолжение" in pages[1] and sum(t.count("💬") - 1 for t in pages) == 4800


@pytest.mark.asyncio
async def test_paused_alerts_are_not_backfilled_and_offers_have_separate_filter(isolated_storage, zabbix):
    await seed_user(_admin(1, admin_level="owner"))
    await seed_user(_admin(2, staff_title="maintenance_engineer"))
    await change_preferences(1, 1, "off_zabbix")
    await change_preferences(2, 2, "full_1")
    await alerts.zabbix_problem_alerts_job(None)
    await change_preferences(2, 2, "resume")
    await alerts.zabbix_problem_alerts_job(None)
    assert storage.outbox_snapshot() == []
    zabbix["problem.get"][0].update(severity="5", acknowledged="1")
    await alerts.zabbix_problem_alerts_job(None)
    (offer,) = _events("incident_offer")
    assert set(offer["recipients"]) == {"2"}
    await change_preferences(2, 2, "off_offer")
    bot = AsyncMock()
    await process_outbox(bot)
    bot.send_message.assert_not_awaited()
    key = offer["completion"]["incident"]
    assert key in (await inc._screen(1, "list", "0", ""))[1].inline_keyboard[0][0].callback_data
    zabbix["problem.get"][0]["suppressed"] = "1"
    assert "не соответствует" in (await inc._screen(1, "down", key, ""))[0]
    assert not _events("incident_open")


@pytest.mark.asyncio
async def test_all_maintenance_does_not_duplicate_hosts_or_change_problem_count(isolated_storage, zabbix):
    await seed_user(_admin(1, admin_level="owner"))
    await seed_user(_user(2, service_tier="subscriber"))
    record = records.build_maintenance_record("all", "planned", 1, 0, 1, "Admin")
    assert await operations.start_maintenance(record, expected_schedule_id="", notice_event=None)
    zabbix["host.get"].append({"hostid": "43", "name": "Узел Б"})
    update, ctx = _callback_update(2, "menu:status")
    await handlers.cmd_health(update, ctx)
    text = update.callback_query.edit_message_text.await_args.args[0]
    assert text.count("Все серверы") == 1 and "🔴 🛠" in text
    assert "Серверов с проблемами: 1" in text and "Серверов на техработах: 2" in text
    assert "Плановое окончание" in text and "Private" not in text
    update, ctx = _callback_update(1, "menu:status")
    await handlers.cmd_health(update, ctx)
    assert update.callback_query.edit_message_text.await_args.args[0].count("🛠") == 2
