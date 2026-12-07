from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import httpx
import pytest

from app import storage
from app.config import TZ
from app.remnawave.account_state import RESERVED_USERNAME, availability
from app.remnawave.administration import Administration, OwnerAction
from app.remnawave.models import utc_datetime, utc_iso
from app.remnawave.queue import OPERATION, PENDING
from app.subscriptions.policy import add_calendar_months
from app.subscriptions.requests.customer import purchase_create_cb, purchase_show_cb
from app.subscriptions.requests.operations import create_request
from app.subscriptions.requests.review_operations import confirm_payment, reject_request
from tests.product_support import _callback_update
from tests.remnawave_support import SQUAD_ID, MockPanel, configure, context, future, panel_user, payment, runtime, seed


def stored(request_id: int) -> dict:
    return storage.service_requests_snapshot()[str(request_id)]


def delivered(kind: str) -> list:
    return [event for _, event in storage.outbox_snapshot() if event["kind"] == kind]


async def due(request_id: int) -> None:
    await storage.update_user_data(lambda config: config.service_requests[str(request_id)][OPERATION].update(due=0))


@pytest.mark.asyncio
async def test_payment_confirmation_queues_atomically_and_provisions_once(isolated_storage, monkeypatch):
    configure(monkeypatch)
    await seed(**{RESERVED_USERNAME: "Ivan_Chernov_2"})
    request = await storage.update_user_data(
        lambda cfg: create_request(cfg, kind="purchase", user_id=42, status="payment_reported")
    )
    request_id = request["id"]
    await storage.update_user_data(lambda cfg: cfg.service_requests[str(request_id)].update(remnawave_period=True))
    owner_meta = storage.get_user_meta_copy(1)
    admin_meta = storage.get_user_meta_copy(2)
    assert (await storage.update_user_data(lambda cfg: confirm_payment(cfg, request_id=request_id, actor=admin_meta)))[
        0
    ] == "owner_only"
    results = await asyncio.gather(
        *(
            storage.update_user_data(lambda cfg: confirm_payment(cfg, request_id=request_id, actor=owner_meta))
            for _ in range(2)
        )
    )
    assert [status for status, _ in results] == ["queued", "queued"]
    assert len([event for event in storage.audit_log_snapshot() if event["action"] == "payment_confirmed"]) == 1
    before = stored(request_id)
    assert before["status"] == PENDING
    assert before["amount_rub"] == 300 and before["period_months"] == 3
    assert not storage.get_user_meta_copy(42)["is_paid"]
    assert not delivered("payment_approved")
    assert (
        await storage.update_user_data(lambda cfg: reject_request(cfg, request_id=request_id, actor=admin_meta))
        == "stale"
    )
    before_create = datetime.now(TZ)
    panel = MockPanel()
    bot = runtime(panel)
    try:
        await bot.start()
        await bot.queue_job(context())
        await bot.queue_job(context())
        assert stored(request_id)["status"] == "approved"
        assert stored(request_id)["payment_confirmed_at"] == before["payment_confirmed_at"]
        assert stored(request_id)["target_end_at"] is None
        meta = storage.get_user_meta_copy(42)
        assert meta["remnawave_id"] == 1
        assert meta["is_paid"] and meta["subscription_name"] == before[OPERATION]["username"]
        assert meta["connection_url"].endswith("/mockNewLink1")
        end = utc_datetime(meta["subscription_end_at"])
        assert abs(end - add_calendar_months(before_create, 3)) < timedelta(seconds=5)
        [(method, payload)] = panel.writes
        assert method == "POST"
        assert payload["username"] == "Ivan_Chernov_2"
        assert payload["telegramId"] == 42 and payload["activeInternalSquads"] == [SQUAD_ID]
        assert payload["trafficLimitBytes"] == 4321 and payload["hwidDeviceLimit"] == 7
        assert payload["trafficLimitStrategy"] == "MONTH_ROLLING"
        assert len(delivered("payment_approved")) == len(delivered("remnawave_link")) == 1
        assert "mockNewLink1" not in repr(delivered("remnawave_link"))
    finally:
        await bot.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [False, True])
async def test_lost_write_response_is_reconciled_after_process_restart(isolated_storage, monkeypatch, existing):
    configure(monkeypatch)
    await seed(
        is_paid=existing,
        service_tier="subscriber" if existing else "basic",
        **({} if existing else {RESERVED_USERNAME: "Ivan_Chernov_2"}),
    )
    panel = MockPanel(*([panel_user()] if existing else []))
    first = runtime(panel)
    try:
        await first.start()
        if existing:
            await first.migration.bind(1, 42, 19, None)
        key = await payment(kind="renewal" if existing else "purchase")
        panel.lose_response = True
        await first.queue_job(context())
        expected = stored(key)[OPERATION]["plan"]["target"]
        assert stored(key)["status"] == PENDING
        assert len(panel.writes) == 1 and not delivered("payment_approved")
    finally:
        await first.close()
    storage.initialize_storage(storage.storage_data_dir())
    await due(key)
    second = runtime(panel)
    try:
        await second.start()
        await second.queue_job(context())
        assert stored(key)["activation_end_at"] == expected
        assert stored(key)["status"] == "approved"
        assert len(panel.writes) == 1
        assert len(delivered("payment_approved")) == 1
    finally:
        await second.close()


@pytest.mark.asyncio
async def test_live_expiry_used_for_two_payments_even_when_local_cache_is_old(isolated_storage, monkeypatch):
    configure(monkeypatch)
    await seed(service_tier="subscriber", is_paid=True)
    panel = MockPanel(panel_user())
    bot = runtime(panel)
    try:
        await bot.start()
        await bot.migration.bind(1, 42, 19, None)
        await bot.queue_job(context())
        new_base = utc_datetime(utc_iso(future(80)))
        panel.replace(19, expireAt=utc_iso(new_base), trafficLimitBytes=2010, hwidDeviceLimit=8)
        first, second = await asyncio.gather(payment(kind="renewal"), payment(kind="renewal", months=2))
        await asyncio.gather(bot.queue_job(context()), bot.queue_job(context()))
        assert len(panel.writes) == 1
        first_deadline = add_calendar_months(new_base.astimezone(TZ), 3)
        assert panel.writes[0] == ("PATCH", {"id": 19, "expireAt": utc_iso(first_deadline)})
        assert stored(first)["status"] == "approved" and stored(second)["status"] == PENDING
        await bot.queue_job(context())
        assert stored(second)["status"] == "approved"
        second_deadline = add_calendar_months(first_deadline, 2)
        assert panel.writes[1] == ("PATCH", {"id": 19, "expireAt": utc_iso(second_deadline)})
        assert panel.users[19]["trafficLimitBytes"] == 2010 and panel.users[19]["hwidDeviceLimit"] == 8
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_expired_payment_starts_at_access_reactivation(isolated_storage, monkeypatch):
    configure(monkeypatch)
    await seed()
    panel = MockPanel(panel_user(status="EXPIRED", expiry=future(-120)))
    bot = runtime(panel)
    try:
        await bot.start()
        await bot.migration.bind(1, 42, 19, None)
        key = await payment()
        start = datetime.now(TZ)
        await bot.queue_job(context())
        assert panel.users[19]["status"] == "ACTIVE"
        assert abs(add_calendar_months(start, 3) - utc_datetime(panel.users[19]["expireAt"])) < timedelta(seconds=5)
        assert stored(key)["status"] == "approved"
        assert list(panel.writes[0][1]) == ["expireAt", "id"]
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_disabled_paid_account_is_held_and_only_retried_after_owner_unblocks(isolated_storage, monkeypatch):
    configure(monkeypatch)
    await seed()
    panel = MockPanel(panel_user(status="DISABLED"))
    bot = runtime(panel)
    try:
        await bot.start()
        await bot.migration.bind(1, 42, 19, None)
        key = await payment()
        await bot.queue_job(context())
        assert stored(key)[OPERATION]["conflict"] == "disabled"
        assert panel.writes == [] and not delivered("payment_approved")
        panel.replace(19, status="ACTIVE")
        await Administration(bot).retry(1, key)
        await bot.queue_job(context())
        assert stored(key)["status"] == "approved"
        assert len(panel.writes) == 1
        assert "status" not in panel.writes[0][1]
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_manual_edit_after_baseline_read_blocks_the_patch(isolated_storage, monkeypatch):
    configure(monkeypatch)
    await seed()
    panel = MockPanel(panel_user())
    bot = runtime(panel)
    try:
        await bot.start()
        await bot.migration.bind(1, 42, 19, None)
        await bot.queue_job(context())
        key = await payment()
        reads = 0
        manual_end = utc_iso(future(120))

        def change_before_final_read(request):
            nonlocal reads
            if request.url.path == "/api/users/19":
                reads += 1
                if reads == 2:
                    panel.replace(19, expireAt=manual_end)
            return None

        panel.before = change_before_final_read
        await bot.queue_job(context())
        assert not panel.writes
        assert stored(key)[OPERATION]["conflict"] == "panel_changed"
        assert panel.users[19]["expireAt"] == manual_end
        admin = Administration(bot)
        token = admin.stage(1, OwnerAction(1, "accept", key))
        await admin.apply_action(1, token)
        assert stored(key)["activation_end_at"] == manual_end
        assert not panel.writes
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_read_failure_after_success_keeps_the_absolute_intent(isolated_storage, monkeypatch):
    configure(monkeypatch)
    await seed()
    panel = MockPanel(panel_user())
    bot = runtime(panel)
    try:
        await bot.start()
        await bot.migration.bind(1, 42, 19, None)
        key = await payment()
        panel.after_write_status = 429
        await bot.queue_job(context())
        plan = stored(key)[OPERATION]["plan"]
        assert plan["sent"] and panel.users[19]["expireAt"] == plan["target"]
        assert stored(key)["status"] == PENDING
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_unconfirmed_activation_does_not_spend_time_during_uncertain_write(isolated_storage, monkeypatch):
    configure(monkeypatch)
    await seed(**{RESERVED_USERNAME: "Ivan_Chernov_2"})
    panel = MockPanel()
    bot = runtime(panel)

    def lose_request(request):
        if request.method == "POST":
            raise httpx.ReadTimeout("unknown outcome", request=request)
        return None

    try:
        await bot.start()
        key = await payment()
        panel.before = lose_request
        await bot.queue_job(context())
        assert stored(key)[OPERATION]["plan"]["sent"]
        panel.before = None
        bot.sync.recheck_at = 0
        await due(key)
        await bot.queue_job(context())
        assert stored(key)[OPERATION]["conflict"] == "activation_time_uncertain"
        assert panel.writes == [] and not delivered("payment_approved")
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_owner_can_resolve_a_paid_operation_after_confirmed_remote_deletion(isolated_storage, monkeypatch):
    configure(monkeypatch)
    await seed()
    panel = MockPanel(panel_user())
    bot = runtime(panel)
    try:
        await bot.start()
        await bot.migration.bind(1, 42, 19, None)
        key = await payment(kind="renewal")
        panel.lose_response = True
        await bot.queue_job(context())
        assert stored(key)[OPERATION]["plan"]["sent"]
        end = panel.users.pop(19)["expireAt"]
        panel.users[20] = panel_user(
            20, 42, name="owner_replacement", short="OwnerReplacement", expiry=utc_datetime(end)
        )
        bot.sync.recheck_at = 0
        await due(key)
        await bot.queue_job(context())
        assert stored(key)[OPERATION]["conflict"] == "deleted"
        await bot.migration.bind(1, 42, 20, 19)
        await bot.worker.accept_panel_state(1, key)
        assert storage.get_user_meta_copy(42)["remnawave_id"] == 20
        assert stored(key)["activation_end_at"] == end
        assert len(panel.writes) == 1
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_outage_stops_new_purchases_but_preserves_reported_money_for_recovery(
    isolated_storage, monkeypatch, caplog
):
    configure(monkeypatch)
    await seed(**{RESERVED_USERNAME: "Ivan_Chernov_2"})
    panel = MockPanel()
    panel.offline = True
    bot = runtime(panel)
    try:
        await bot.start()
        await bot.queue_job(context())
        assert not availability.is_fresh()
        for callback, handler in (
            ("subscription:buy", purchase_show_cb),
            ("subscription:buyconfirm", purchase_create_cb),
        ):
            update, ctx = _callback_update(42, callback)
            await handler(update, ctx)
            assert "временно недоступны" in update.callback_query.edit_message_text.call_args.args[0]
        assert not storage.service_requests_snapshot()
        key = await payment()
        assert stored(key)["status"] == PENDING and not panel.writes
    finally:
        await bot.close()
    storage.initialize_storage(storage.storage_data_dir())
    panel.offline = False
    restored = runtime(panel)
    try:
        await restored.start()
        await restored.queue_job(context())
        assert stored(key)["status"] == "approved"
        assert availability.is_fresh()
        assert "sensitive exception detail" not in caplog.text
    finally:
        await restored.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["legacy", "remotely_existing"])
async def test_provisioning_never_creates_a_replacement_or_duplicate(isolated_storage, monkeypatch, reason):
    configure(monkeypatch)
    fields = {"connection_url": "https://sub.example.test/user/legacy"} if reason == "legacy" else {}
    await seed(**{RESERVED_USERNAME: "Ivan_Chernov_2", **fields})
    panel = MockPanel(*([panel_user()] if reason == "remotely_existing" else []))
    bot = runtime(panel)
    try:
        await bot.start()
        key = await payment()
        await bot.queue_job(context())
        assert not panel.writes
        expected = "needs_link" if reason == "legacy" else "existing_panel_account"
        assert stored(key)[OPERATION]["conflict"] == expected
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_owner_can_provision_an_account_without_recording_payment(isolated_storage, monkeypatch):
    configure(monkeypatch)
    await seed(**{RESERVED_USERNAME: "Ivan_Chernov_2"})
    panel = MockPanel()
    bot = runtime(panel)
    try:
        await bot.start()
        admin = Administration(bot)
        token = admin.stage(1, OwnerAction(1, "create", 42, end=future()))
        await admin.apply_action(1, token)
        assert panel.writes == []
        await bot.queue_job(context())
        assert len(panel.writes) == 1
        assert storage.get_user_meta_copy(42)["remnawave_id"] == 1
        assert not storage.get_user_meta_copy(42)["is_paid"]
        assert not delivered("payment_approved")
    finally:
        await bot.close()
