from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import httpx
import pytest

from app import storage
from app.remnawave.account_state import availability
from app.remnawave.client import PAGE_SIZE, PanelError
from app.remnawave.models import PanelUser, utc_iso
from app.subscriptions.connections import connection_show_cb, subscription_show
from tests.product_support import _callback_update
from tests.remnawave_support import MockPanel, configure, context, future, panel_user, runtime, seed


@pytest.mark.asyncio
async def test_sync_mirrors_technical_changes_without_commercial_or_customer_notifications(
    isolated_storage, monkeypatch
):
    configure(monkeypatch)
    await seed(nickname="Иван", paid_at="2025-01-03T08:12:04Z", service_tier="subscriber", is_paid=True)
    panel = MockPanel(panel_user())
    bot = runtime(panel)
    try:
        await bot.start()
        await bot.migration.bind(1, 42, 19, None)
        panel.device_counts[19] = 3
        end = utc_iso(future(11))
        panel.replace(
            19,
            username="manual_rename",
            expireAt=end,
            shortUuid="ReissuedKey",
            subscriptionUrl="https://sub.example.test/new/ReissuedKey",
            trafficLimitBytes=40 * 1024**3,
            trafficLimitStrategy="MONTH",
            hwidDeviceLimit=7,
            status="DISABLED",
        )
        await bot.sync_job(context())
        meta = storage.get_user_meta_copy(42)
        assert meta["nickname"] == "Иван" and meta["is_paid"]
        assert meta["paid_at"] == "2025-01-03T08:12:04Z"
        assert meta["subscription_name"] == "manual_rename"
        assert meta["subscription_end_at"] == end
        assert meta["connection_url"].endswith("ReissuedKey")
        cache = meta["remnawave_cache"]
        assert cache["deadline_seen_at"]
        assert cache["traffic_limit"] == 40 * 1024**3 and cache["traffic_strategy"] == "MONTH"
        assert cache["hwid_limit"] == 7 and cache["hwid_count"] == 3 and cache["status"] == "DISABLED"
        raw = repr(meta)
        assert not any(
            value in raw
            for value in ("synthetic-private-hardware-id", "synthetic-protocol-secret", "activeInternalSquads")
        )
        assert panel.writes == [] and storage.outbox_snapshot() == []
        prior = storage.storage_revision()
        await bot.sync_job(context())
        assert storage.storage_revision() == prior
        assert storage.get_user_meta_copy(42)["remnawave_cache"]["deadline_seen_at"] == cache["deadline_seen_at"]
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_conflicts_deleted_remote_only_and_local_only_have_distinct_states(isolated_storage, monkeypatch):
    configure(monkeypatch)
    await seed()
    await storage.upsert_user_meta(43, {"user_id": 43, "connection_url": "https://sub.example.test/legacy"})
    panel = MockPanel(panel_user(), panel_user(20, None, name="unlinked_panel", short="PanelOnly"))
    bot = runtime(panel)
    try:
        await bot.start()
        await bot.migration.bind(1, 42, 19, None)
        await bot.queue_job(context())
        assert storage.get_user_meta_copy(43)["remnawave_issue"] == "local_only"
        assert bot.sync.unlinked == {20: "unlinked_panel"}
        panel.replace(19, telegramId=999)
        await bot.sync_job(context())
        assert storage.get_user_meta_copy(42)["remnawave_issue"] == "telegram_conflict"
        assert panel.users[19]["telegramId"] == 999
        panel.users.pop(19)
        await bot.sync_job(context())
        account = storage.get_user_meta_copy(42)
        assert account["remnawave_issue"] == "deleted"
        assert account["remnawave_id"] == 19 and account["connection_url"]
        assert ("GET", "/api/users/19", {}) in panel.calls
        assert panel.writes == []
        recipients = [event["recipients"] for _, event in storage.outbox_snapshot()]
        assert recipients and all(list(row) == ["1"] for row in recipients)
    finally:
        await bot.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["truncated", "second_page", "mixed_404", "denied", "hwid"])
async def test_partial_failures_never_mark_accounts_deleted(isolated_storage, monkeypatch, failure):
    configure(monkeypatch)
    await seed()
    panel = MockPanel(panel_user())
    bot = runtime(panel)
    try:
        await bot.start()
        await bot.migration.bind(1, 42, 19, None)
        await bot.queue_job(context())
        assert availability.is_fresh()
        old_end = storage.get_user_meta_copy(42)["subscription_end_at"]

        def partial(request):
            path = request.url.path
            if path == "/api/users/stream":
                if failure == "truncated":
                    return panel.ok({"users": [], "hasMore": True, "nextCursor": "19"})
                if failure == "second_page":
                    if "cursor" in request.url.params:
                        return httpx.Response(502)
                    rows = [panel_user(uid, None, short=f"x{uid}") for uid in range(20, PAGE_SIZE + 20)]
                    return panel.ok({"users": rows, "hasMore": True, "nextCursor": str(rows[-1]["id"])})
                if failure != "hwid":
                    return panel.ok({"users": [], "hasMore": False, "nextCursor": None})
            if path == "/api/users/19":
                if failure == "mixed_404":
                    return httpx.Response(404, text="reverse proxy")
                if failure == "denied":
                    return httpx.Response(403)
            if path == "/api/hwid/devices/19" and failure == "hwid":
                return httpx.Response(401)
            return None

        panel.before = partial
        await bot.sync_job(context())
        assert not availability.is_fresh()
        meta = storage.get_user_meta_copy(42)
        assert not meta.get("remnawave_issue") and meta["subscription_end_at"] == old_end
        assert storage.outbox_snapshot() == []
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_complete_ordered_cursor_iteration(isolated_storage):
    panel = MockPanel(*(panel_user(uid, None, short=f"Id{uid}") for uid in range(1, PAGE_SIZE + 2)))
    client = panel.client()
    try:
        rows = await client.list_users()
        assert [user.id for user in rows] == list(range(1, PAGE_SIZE + 2))
        assert panel.calls[-1] == ("GET", "/api/users/stream", {"size": str(PAGE_SIZE), "cursor": str(PAGE_SIZE)})
        panel.before = lambda request: panel.ok({"users": [], "hasMore": False, "nextCursor": "20"})
        with pytest.raises(PanelError, match="invalid_pagination"):
            await client.list_users()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_dashboard_only_reads_own_account_and_formats_limits(isolated_storage, monkeypatch):
    configure(monkeypatch)
    await seed()
    await storage.upsert_user_meta(43, {"user_id": 43, "enabled": True})
    panel = MockPanel(panel_user(), panel_user(20, 43, name="another_private_name", short="OtherLink"))
    panel.device_counts[19] = 2
    bot = runtime(panel)
    try:
        await bot.start()
        await bot.migration.bind(1, 42, 19, None)
        await bot.migration.bind(1, 43, 20, None)
        await bot.queue_job(context())
        update, ctx = _callback_update(42, "menu:subscription")
        await subscription_show(update, ctx)
        text = update.callback_query.edit_message_text.call_args.args[0]
        assert "panel_user" in text and "another_private_name" not in text
        assert "1 ГиБ / без лимита" in text
        assert "Зарегистрировано устройств: <b>2</b> · лимит: <b>без лимита</b>" in text
        spoofed, other_ctx = _callback_update(42, "subscription:connection:43")
        other_ctx.bot = AsyncMock()
        await connection_show_cb(spoofed, other_ctx)
        payload = other_ctx.bot.send_message.call_args.kwargs
        assert payload["chat_id"] == 42 and "OtherLink" not in payload["text"]
        assert panel.users[19]["shortUuid"] in payload["text"]
        panel.replace(19, hwidDeviceLimit=None)
        await bot.sync_job(context())
        await subscription_show(update, ctx)
        text = update.callback_query.edit_message_text.call_args.args[0]
        assert "лимит: <b>по настройкам панели</b>" in text
    finally:
        await bot.close()


@pytest.mark.parametrize("stamp", ["2026-07-14T01:06:10.345+03:00", "2026-07-13T22:06:10.345Z"])
def test_panel_dates_are_converted_to_utc(stamp):
    sample = panel_user()
    sample["expireAt"] = stamp
    assert PanelUser.model_validate(sample).expires_at == datetime(2026, 7, 13, 22, 6, 10, 345000, timezone.utc)


@pytest.mark.parametrize("stamp", ["2026-07-14T01:06:10.345", "2026-07-14T01:06:10.345+03:00Z", None, 123])
def test_panel_dates_require_a_single_explicit_zone(stamp):
    sample = panel_user()
    sample["expireAt"] = stamp
    with pytest.raises(ValueError):
        PanelUser.model_validate(sample)
