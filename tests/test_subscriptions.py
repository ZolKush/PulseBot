"""Trial and paid access through Telegram and the durable payment queue."""

import asyncio
from datetime import datetime, timedelta

import pytest
from telegram.ext import ConversationHandler

from app import storage
from app.config import TZ
from app.persistence import SQLiteBackend
from app.remnawave.account_state import RESERVED_USERNAME
from app.subscriptions.requests import customer, input_processing, lifecycle, payment_reports, review_handlers, state
from app.subscriptions.requests.operations import create_request
from app.subscriptions.requests.review_operations import confirm_payment
from tests.product_support import _admin, _callback_update, _user, seed_user


@pytest.mark.asyncio
async def test_trial_is_issued_only_once(isolated_storage, monkeypatch):
    now = datetime(2026, 7, 15, 12, tzinfo=TZ)
    monkeypatch.setattr(state, "now", lambda: now)
    await seed_user(_admin(1))
    await seed_user(_user(42))

    def apply(data):
        return customer.apply_trial_comment(data, user_id=42, comment="Проверка подключения")

    result, key = await storage.update_user_data(apply)
    assert result == "created"
    update, context = _callback_update(1, f"product:req:approve:{key}")
    assert await review_handlers.product_request_action_cb(update, context) == state.PRODUCT_INPUT
    update.callback_query = None
    update.effective_message.text = "https://connect.test/trial"
    assert await input_processing.product_text_input(update, context) == ConversationHandler.END
    assert storage.get_user_meta_copy(42)["trial_end_at"] == (now + timedelta(hours=24)).isoformat()
    assert (await storage.update_user_data(apply))[0] == "issued"


@pytest.mark.asyncio
async def test_purchase_requires_owner_then_expires_once(isolated_storage, monkeypatch):
    now = datetime(2026, 7, 15, 12, tzinfo=TZ)
    deadline = now + timedelta(days=90)
    monkeypatch.setattr(state, "now", lambda: now)

    def seed(data):
        data.authorized_users = {"1": _admin(1, admin_level="owner"), "2": _admin(2), "42": _user(42)}
        data.product_settings.update(payment_message="Перевод {amount} ₽", current_period_end=deadline.isoformat())

    await storage.update_user_data(seed)
    await customer.purchase_create_cb(*_callback_update(42, "subscription:buyconfirm"))
    [key] = storage.service_requests_snapshot()

    def status():
        return storage.service_requests_snapshot()[key]["status"]

    assert status() == "pending"
    await review_handlers.product_request_action_cb(*_callback_update(2, f"product:req:requisites:{key}"))
    assert status() == "requisites_sent"
    await payment_reports.payment_reported_cb(*_callback_update(42, f"subscription:paid:{key}"))
    assert status() == "payment_reported"
    await review_handlers.product_request_action_cb(*_callback_update(2, f"product:req:confirm:{key}"))
    assert status() == "payment_reported"
    assert not storage.get_user_meta_copy(42)["is_paid"]

    update, context = _callback_update(1, f"product:req:confirm:{key}")
    assert await review_handlers.product_request_action_cb(update, context) == state.PRODUCT_INPUT
    update.callback_query = None
    update.effective_message.text = "https://connect.test/paid"
    await input_processing.product_text_input(update, context)
    current = storage.get_user_meta_copy(42)
    assert status() == "approved"
    assert current["service_tier"] == "subscriber" and current["is_paid"]
    assert current["subscription_end_at"] == deadline.isoformat()
    assert current["connection_url"] == update.effective_message.text

    monkeypatch.setattr(state, "now", lambda: deadline + timedelta(minutes=1))
    await lifecycle.subscription_lifecycle_job(context)
    await lifecycle.subscription_lifecycle_job(context)
    assert storage.get_user_meta_copy(42)["service_tier"] == "basic"
    assert [event["kind"] for _, event in storage.outbox_snapshot()].count("subscription_expired") == 1


@pytest.mark.asyncio
async def test_panel_payment_is_recorded_once_and_stays_pending_until_verified(isolated_storage):
    def seed(data):
        data.authorized_users = {
            "1": _admin(1, admin_level="owner"),
            "42": _user(42, **{RESERVED_USERNAME: "User_Test"}),
        }
        request = create_request(data, kind="purchase", user_id=42, status="payment_reported")
        request["remnawave_period"] = True
        return request["id"]

    key = await storage.update_user_data(seed)

    def confirm(data):
        return confirm_payment(data, request_id=key, actor=data.authorized_users["1"])[0]

    assert await asyncio.gather(storage.update_user_data(confirm), storage.update_user_data(confirm)) == [
        "queued",
        "queued",
    ]
    storage.initialize_storage(isolated_storage)
    assert storage.service_requests_snapshot()[str(key)]["status"] == state.ACTIVATION_PENDING
    assert not storage.get_user_meta_copy(42)["is_paid"]
    assert [entry["action"] for entry in SQLiteBackend(isolated_storage).inspect().data("audit.events")].count(
        "payment_confirmed"
    ) == 1
    assert all(event["kind"] != "payment_approved" for _, event in storage.outbox_snapshot())


@pytest.mark.asyncio
async def test_date_confirmation_rechecks_owner_after_answer_and_skips_unpaid(isolated_storage):
    from app.subscriptions.requests.confirmation import product_confirm_cb

    await seed_user(_admin(1, admin_level="owner"))
    await seed_user(_user(42, service_tier="subscriber", is_paid=True))
    await seed_user(_user(43))
    update, context = _callback_update(1, "product:confirm:apply")
    deadline = "2030-10-01T10:00:00+03:00"
    context.user_data[state.CTX_PENDING] = {"kind": "user_end", "target_uid": 42, "target_end_at": deadline}

    async def lose_access():
        await seed_user(_admin(1, admin_level="owner", access_state="logged_out"))

    update.callback_query.answer.side_effect = lose_access
    await product_confirm_cb(update, context)
    assert not storage.get_user_meta_copy(42).get("subscription_end_at")
    assert not SQLiteBackend(isolated_storage).inspect().data("audit.events")
    await seed_user(_admin(1, admin_level="owner"))
    update.callback_query.answer.side_effect = None
    context.user_data[state.CTX_PENDING] = {"kind": "mass_date", "target_ids": [42, 42, 43], "target_end_at": deadline}
    await product_confirm_cb(update, context)
    storage.initialize_storage(isolated_storage)
    assert storage.get_user_meta_copy(42)["subscription_end_at"] == state.parse_datetime(deadline).isoformat()
    assert not storage.get_user_meta_copy(43).get("subscription_end_at")
    assert [row["action"] for row in SQLiteBackend(isolated_storage).inspect().data("audit.events")] == [
        "subscription_end_changed_mass"
    ]
