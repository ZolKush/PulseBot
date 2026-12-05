from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app import storage
from app.config import SETTINGS
from app.remnawave.models import utc_iso
from tests.remnawave_support import HOOK_SECRET, MockPanel, configure, context, panel_user, runtime, seed


def outgoing(event: str, *, age: int = 0) -> tuple[bytes, dict[str, str]]:
    stamp = utc_iso(datetime.now(timezone.utc) - timedelta(seconds=age))
    scope = event.split(".")[0]
    data = {"id": 19, "telegramId": 999, "status": "DISABLED", "subscriptionUrl": "https://sub.example.test/private"}
    if scope == "user_hwid_devices":
        data = {"user": data, "hwidUserDevice": {"hwid": "test-private-device"}}
    body = json.dumps({"scope": scope, "event": event, "timestamp": stamp, "data": data}).encode()
    signature = hmac.new(HOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return body, {
        "Content-Type": "application/json",
        "X-Remnawave-Signature": signature,
        "X-Remnawave-Timestamp": stamp,
    }


@pytest.mark.asyncio
async def test_real_listener_checks_hmac_freshness_persistent_dedup_and_current_state(
    isolated_storage, monkeypatch, caplog
):
    configure(monkeypatch)
    monkeypatch.setattr(SETTINGS, "REMNAWAVE_WEBHOOK_PORT", 0)
    await seed()
    panel = MockPanel(panel_user())
    bot = runtime(panel, webhook=True)
    try:
        await bot.start()
        await bot.migration.bind(1, 42, 19, None)
        await bot.queue_job(context())
        listener = bot.webhook._listener
        url = f"http://127.0.0.1:{listener.sockets[0].getsockname()[1]}/remnawave/webhook"
        old_event, headers = outgoing("user.modified", age=180)
        async with httpx.AsyncClient(trust_env=False) as http:
            response = await http.post(url, content=old_event + b" ", headers=headers)
            assert response.status_code == 403
            response = await http.post(url, content=old_event, headers={**headers, "X-Remnawave-Timestamp": "corrupt"})
            assert response.status_code == 403
            stale, signed = outgoing("user.deleted", age=401)
            assert (await http.post(url, content=stale, headers=signed)).status_code == 403
            assert await bot.store.inbox() == []
            assert (await http.post(url, content=old_event, headers=headers)).status_code == 200
            assert (await http.post(url, content=old_event, headers=headers)).status_code == 200
            assert len(await bot.store.inbox()) == 1
            panel.replace(19, status="ACTIVE", hwidDeviceLimit=9)
            panel.device_counts[19] = 4
            event, device_headers = outgoing("user_hwid_devices.added")
            assert (await http.post(url, content=event, headers=device_headers)).status_code == 200
            await bot.queue_job(context())
            cached = storage.get_user_meta_copy(42)["remnawave_cache"]
            assert cached["status"] == "ACTIVE" and cached["hwid_count"] == 4 and cached["hwid_limit"] == 9
            assert await bot.store.inbox() == []
            storage.initialize_storage(storage.storage_data_dir())
            assert (await http.post(url, content=old_event, headers=headers)).status_code == 200
            assert await runtime(panel).store.inbox() == []
        assert not panel.writes
        assert not storage.outbox_snapshot()
        assert all(
            value not in caplog.text for value in (HOOK_SECRET, "test-private-device", "sub.example.test/private")
        )
    finally:
        await bot.close()
