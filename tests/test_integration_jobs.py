"""Scheduled integration work with isolated SQLite and synthetic API responses."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app import storage
from app.monitoring import jobs as alerts
from app.monitoring.status import handlers
from app.monitoring.zabbix import Host, Problem, ZabbixClient
from app.persistence.remnawave import RemnaWaveStore
from app.remnawave import sync
from app.remnawave.account_state import availability, project
from app.remnawave.client import PanelClient, PanelError
from app.remnawave.models import PanelUser
from app.remnawave.runtime import Integration
from tests.product_support import _admin, _callback_update, _user, seed_user

pytestmark = pytest.mark.asyncio


def _remote(uid):
    return {
        "id": uid,
        "username": f"Test_User_{uid}",
        "shortUuid": f"test{uid}",
        "subscriptionUrl": f"https://panel.example.test/test{uid}",
        "expireAt": "2035-01-01T00:00:00Z",
        "createdAt": "2025-01-01T00:00:00Z",
        "updatedAt": "2025-01-02T00:00:00Z",
        "status": "ACTIVE",
        "telegramId": uid,
        "trafficLimitBytes": 0,
        "trafficLimitStrategy": "NO_RESET",
        "userTraffic": {"usedTrafficBytes": 10},
        "hwidDeviceLimit": None,
    }


async def _linked_users(source, count):
    profiles = {
        str(uid): project(_user(uid), PanelUser.model_validate(_remote(uid)), 0, source) for uid in range(1, count + 1)
    }
    await storage.update_user_data(lambda data: data.authorized_users.update(profiles))


@pytest.fixture
def panel_store(isolated_storage, monkeypatch):
    monkeypatch.setattr(availability, "ready", False)
    monkeypatch.setattr(availability, "checked_at", 0.0)
    monkeypatch.setattr(availability, "global_hwid", None)
    return RemnaWaveStore(isolated_storage)


async def test_hwid_readers_refill_without_waiting_for_the_slowest_and_drain_on_error():
    active = set()
    started = []
    fifth = asyncio.Event()

    async def count(uid):
        started.append(uid)
        active.add(uid)
        assert len(active) <= 4
        try:
            if uid == 1:
                await fifth.wait()
            elif uid == 5:
                fifth.set()
                raise PanelError("rate_limited", delay=60)
            await asyncio.sleep(0)
            return uid
        finally:
            active.remove(uid)

    worker = sync.Synchronizer(SimpleNamespace(count_devices=count), None)
    with pytest.raises(PanelError, match="rate_limited"):
        await asyncio.wait_for(worker._counts(set(range(1, 21))), 3)
    assert started == [1, 2, 3, 4, 5]
    assert not active


async def test_busy_sync_is_replayed_after_pause_and_backoff_with_atomic_publication(panel_store):
    paths = []
    fail = True

    def respond(request):
        path = request.url.path
        paths.append(path)
        if path == "/api/users/stream":
            result = {"users": [_remote(1)], "hasMore": False, "nextCursor": None}
        elif path == "/api/users/2":
            return httpx.Response(404, json={"errorCode": "A025"})
        elif path == "/api/hwid/devices/1":
            if fail:
                return httpx.Response(429, headers={"Retry-After": "30"})
            result = {"total": 7}
        else:
            assert path == "/api/subscription-settings"
            result = {"hwidSettings": None}
        return httpx.Response(200, json={"response": result})

    client = PanelClient("https://panel.example.test", "synthetic", timeout=2, transport=httpx.MockTransport(respond))
    integration = Integration(client, panel_store, enabled=True)
    try:
        await _linked_users(client.source, 2)
        await integration.start()
        integration.sync.connected = True
        async with integration.sync.lock:
            await integration.sync_job(None)
        integration.paused = True
        await integration.queue_job(None)
        assert not paths
        integration.paused = False
        await integration.queue_job(None)
        assert paths == ["/api/users/stream", "/api/users/2", "/api/hwid/devices/1"]
        assert not storage.get_user_meta_copy(2).get("remnawave_issue")
        await integration.queue_job(None)
        assert len(paths) == 3

        fail = False
        client._not_before = integration.sync.recheck_at = 0
        await integration.queue_job(None)
        await integration.queue_job(None)
        assert paths.count("/api/users/stream") == 2
        assert paths.count("/api/subscription-settings") == 1
        assert storage.get_user_meta_copy(1)["remnawave_cache"]["hwid_count"] == 7
        assert storage.get_user_meta_copy(2)["remnawave_issue"] == "deleted"
    finally:
        await integration.close()


async def test_webhooks_publish_once_and_keep_newer_failed_and_rebound_ids(panel_store, monkeypatch):
    await panel_store.install(backup=False)
    await _linked_users("synthetic", 4)
    for uid in range(1, 5):
        await panel_store.receive(bytes([uid]), uid)

    async def get_user(uid):
        await asyncio.sleep(0)
        if uid == 1:
            await panel_store.receive(b"new", uid)
        elif uid == 2:
            await storage.update_user_data(lambda cfg: cfg.authorized_users["2"].update(remnawave_id=20))
        elif uid == 3:
            raise PanelError("server")
        return PanelUser.model_validate(_remote(uid))

    async def list_users(telegram_id):
        return [PanelUser.model_validate(_remote(telegram_id))]

    client = SimpleNamespace(
        source="synthetic",
        get_user=get_user,
        list_users=list_users,
        count_devices=AsyncMock(return_value=6),
    )
    worker = sync.Synchronizer(client, panel_store)
    publish = AsyncMock(wraps=storage.update_user_data)
    acknowledge = AsyncMock(wraps=panel_store.mark_webhooks_handled)
    monkeypatch.setattr(sync, "update_user_data", publish)
    monkeypatch.setattr(panel_store, "mark_webhooks_handled", acknowledge)
    await worker.webhook_batch()
    publish.assert_awaited_once()
    acknowledge.assert_awaited_once()
    assert sorted(acknowledge.await_args.args[0]) == [(1, 1), (4, 4)]
    assert await panel_store.inbox() == [(2, 2), (3, 3), (1, 5)]
    assert storage.get_user_meta_copy(2)["remnawave_id"] == 20
    for uid in (1, 4):
        assert storage.get_user_meta_copy(uid)["remnawave_cache"]["hwid_count"] == 6
    assert worker.failures == 1
    publish.side_effect = RuntimeError("publication failed")
    client.get_user = AsyncMock(return_value=None)
    with pytest.raises(RuntimeError, match="publication failed"):
        await worker.webhook_batch()
    acknowledge.assert_awaited_once()
    assert await panel_store.inbox() == [(2, 2), (3, 3), (1, 5)]


async def test_cancelled_webhook_reads_drain_and_new_bindings_require_a_fresh_read(panel_store):
    await panel_store.install(backup=False)
    for uid in range(1, 5):
        await panel_store.receive(bytes([uid]), uid)
    busy = asyncio.Event()
    started = set()
    finished = set()

    async def wait_for_cancel(uid):
        started.add(uid)
        if len(started) == 4:
            busy.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            finished.add(uid)

    client = SimpleNamespace(source="synthetic", get_user=wait_for_cancel)
    worker = sync.Synchronizer(client, panel_store)
    task = asyncio.create_task(worker.webhook_batch())
    await asyncio.wait_for(busy.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished == started
    assert len(await panel_store.inbox()) == 4

    async def get_user(uid):
        if uid == 1:
            await _linked_users(client.source, 1)
        return PanelUser.model_validate(_remote(uid))

    client.get_user = get_user
    await worker.webhook_batch()
    assert worker.unlinked.keys() == {2, 3, 4}
    assert await panel_store.inbox() == [(1, 1)]
    client.list_users = AsyncMock(return_value=[])
    await worker.webhook_batch()
    assert await panel_store.inbox() == [(1, 1)]


async def test_poll_skips_unchanged_state_but_retries_unreported_events(isolated_storage, monkeypatch):
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.hosts.return_value = (Host("1", "Test"),)
    monkeypatch.setattr(alerts, "ZabbixClient", lambda *_: client)
    write = AsyncMock(wraps=storage.update_important_data)
    monkeypatch.setattr(alerts, "update_important_data", write)

    async def poll(*problems):
        client.problems.return_value = problems
        await alerts.zabbix_problem_alerts_job(None)

    active = Problem("1", "10", 4, False)
    muted = Problem("1", "10", 4, False, suppressed=True)
    await poll(active)
    assert not storage.outbox_snapshot()
    await seed_user(_admin(1))
    await poll(active)
    assert len(storage.outbox_snapshot()) == 1
    write.reset_mock()
    await poll(muted)
    await poll(active)
    write.assert_not_awaited()
    await poll()
    write.assert_awaited_once()
    assert not storage.zabbix_alerts_snapshot()["queued_event_ids"]
    await poll(muted)
    write.assert_awaited_once()
    await poll(active)
    assert len(storage.outbox_snapshot()) == 2


@pytest.mark.parametrize("overtake", ["answer", "host.get"])
async def test_zabbix_discards_stale_work_and_requests_comments_only_for_details(
    isolated_storage, monkeypatch, overtake
):
    await seed_user(_admin(1))
    calls = []
    comments = []
    newer, context = _callback_update(1, "status:hosts:0")

    async def supersede():
        await handlers.status_hosts_cb(newer, context)

    async def respond(request):
        rpc = json.loads(request.content)
        calls.append(rpc["method"])
        if rpc["method"] == "host.get":
            if overtake == "host.get" and len(calls) == 1:
                await supersede()
            result = [{"hostid": "1", "name": "Test"}]
        else:
            assert rpc["method"] == "problem.get"
            comments.append("selectAcknowledges" in rpc["params"])
            result = []
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    def client(*args):
        return ZabbixClient("https://zabbix.example.test", "synthetic", transport=httpx.MockTransport(respond))

    monkeypatch.setattr(handlers, "ZabbixClient", client)
    old, context = _callback_update(1, "status:issues:0")
    if overtake == "answer":
        old.callback_query.answer.side_effect = supersede
    await handlers.status_issues_cb(old, context)
    old.callback_query.edit_message_text.assert_not_awaited()
    newer.callback_query.edit_message_text.assert_awaited_once()
    assert calls.count("host.get") == (1 if overtake == "answer" else 2)
    assert comments == [False]
    detail, context = _callback_update(1, "status:hostissues:1:0")
    await handlers.status_host_page_cb(detail, context)
    assert comments == [False, True]
