from __future__ import annotations

from datetime import timedelta

import pytest

from app import storage
from app.remnawave.account_state import RESERVED_USERNAME
from app.remnawave.client import PanelError
from app.remnawave.models import utc_iso
from app.subscriptions.requests import state
from app.subscriptions.requests.confirmation import product_confirm_cb
from app.subscriptions.requests.customer import purchase_create_cb
from app.subscriptions.requests.lifecycle import subscription_lifecycle_job
from app.subscriptions.requests.payment_reports import payment_reported_cb, renewal_reported_cb
from app.subscriptions.requests.review_handlers import product_request_action_cb
from tests.product_support import _callback_update
from tests.remnawave_support import MockPanel, configure, context, future, panel_user, runtime, seed


@pytest.mark.asyncio
async def test_normal_telegram_purchase_stores_confirmation_during_outage(isolated_storage, monkeypatch):
    configure(monkeypatch)
    await seed(**{RESERVED_USERNAME: "Ivan_Chernov_2"})
    await storage.update_user_data(
        lambda cfg: cfg.product_settings.update(payment_message="Перевод {amount} ₽ · {months} · {access_until}")
    )
    panel = MockPanel()
    bot = runtime(panel)
    try:
        await bot.start()
        await bot.queue_job(context())
        update, ctx = _callback_update(42, "subscription:buyconfirm")
        await purchase_create_cb(update, ctx)
        [request] = storage.service_requests_snapshot().values()
        key = request["id"]
        assert request["status"] == "pending" and request["remnawave_period"]
        update, ctx = _callback_update(2, f"product:req:requisites:{key}")
        await product_request_action_cb(update, ctx)
        assert storage.service_requests_snapshot()[str(key)]["status"] == "requisites_sent"
        assert any(
            "по истечении оплаченного срока" in event["payload"]["text"]
            for _, event in storage.outbox_snapshot()
            if event["kind"] == "payment_requisites"
        )
        panel.offline = True
        await bot.sync_job(context())
        update, ctx = _callback_update(42, f"subscription:paid:{key}")
        await payment_reported_cb(update, ctx)
        update, ctx = _callback_update(1, f"product:req:confirm:{key}")
        await product_request_action_cb(update, ctx)
        assert storage.service_requests_snapshot()[str(key)]["status"] == state.ACTIVATION_PENDING
        assert "поставлена в очередь" in update.callback_query.edit_message_text.call_args.args[0]
        assert not panel.writes
        panel.offline = False
        bot.sync.recheck_at = 0
        await bot.queue_job(context())
        assert storage.service_requests_snapshot()[str(key)]["status"] == "approved"
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_manual_payment_confirmation_preserves_fixed_date_and_deduplicates(isolated_storage, monkeypatch):
    configure(monkeypatch)
    await seed(**{RESERVED_USERNAME: "Ivan_Chernov_2"})
    panel = MockPanel()
    bot = runtime(panel)
    try:
        await bot.start()
        deadline = utc_iso(future(14))
        pending = {
            "kind": "manualpay",
            "target_uid": 42,
            "target_end_at": deadline,
            "payment_key": "temporary-test-key",
        }
        for _ in range(2):
            update, ctx = _callback_update(1, "product:confirm:apply")
            ctx.user_data[state.CTX_PENDING] = pending.copy()
            await product_confirm_cb(update, ctx)
        [request] = storage.service_requests_snapshot().values()
        assert request["status"] == state.ACTIVATION_PENDING
        await bot.queue_job(context())
        assert panel.writes[0][1]["expireAt"] == deadline
        current = storage.service_requests_snapshot()[str(request["id"])]
        assert state.parse_datetime(current["target_end_at"]) == state.parse_datetime(current["activation_end_at"])
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_expired_linked_subscriber_can_report_renewal_but_an_unavailable_panel_blocks_new_report(
    isolated_storage, monkeypatch
):
    configure(monkeypatch)
    await seed(service_tier="subscriber", is_paid=True)
    await storage.update_user_data(lambda cfg: cfg.product_settings.update(payment_message="Оплата {amount} ₽"))
    panel = MockPanel(panel_user(status="EXPIRED", expiry=future(-1)))
    bot = runtime(panel)
    try:
        await bot.start()
        await bot.migration.bind(1, 42, 19, None)
        await bot.queue_job(context())
        await bot.sync.failed(PanelError("connection", temporary=True))
        update, ctx = _callback_update(42, "subscription:renew")
        await renewal_reported_cb(update, ctx)
        assert not storage.service_requests_snapshot()
        bot.sync.recheck_at = 0
        await bot.queue_job(context())
        await renewal_reported_cb(update, ctx)
        [request] = storage.service_requests_snapshot().values()
        assert request["kind"] == "renewal" and request["status"] == "payment_reported"
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_manual_expiry_change_does_not_trigger_a_new_reminder_immediately(isolated_storage, monkeypatch):
    configure(monkeypatch)
    await seed(service_tier="subscriber", is_paid=True)
    panel = MockPanel(panel_user())
    bot = runtime(panel)
    try:
        await bot.start()
        await bot.migration.bind(1, 42, 19, None)
        await bot.queue_job(context())
        panel.replace(19, expireAt=utc_iso(future() - timedelta(days=19, hours=12)))
        await bot.sync_job(context())
        await subscription_lifecycle_job(context())
        assert not any(event["kind"].startswith("subscription_reminder_") for _, event in storage.outbox_snapshot())
    finally:
        await bot.close()
