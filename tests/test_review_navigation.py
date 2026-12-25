"""Outstanding reviews must follow the message, its current owner and their permissions."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import TimedOut

from app import storage
from app.messaging import outbox, review_sync
from app.messaging.payloads import message_payload
from app.messaging.review_navigation import retire_review_card_for_navigation
from app.messaging.review_sync import review_completion
from app.persistence import SQLiteBackend
from tests.product_support import _admin, _callback_update, _user, seed_user

pytestmark = pytest.mark.asyncio
GENERATION = "2024-01-02T03:04:05+00:00"


async def _queue_review(kind: str, *, owner: bool = False, keep_dead: bool = False):
    access = kind == "access_request"
    event = storage.make_outbox_event(
        kind=kind,
        recipient_ids=[42, 43] if keep_dead else [42],
        payload=message_payload("test"),
        completion=review_completion(
            scope="access" if access else "service", target_id=7 if access else 1, generation=GENERATION
        ),
    )
    if keep_dead:
        event["recipients"]["43"]["status"] = "dead_letter"

    def prepare(data):
        data.authorized_users["42"] = _admin(42, admin_level="owner" if owner else "admin")
        data.authorized_users["7"] = _user(7, access_requested_at=GENERATION)
        if not access:
            data.service_requests["1"] = {"id": 1, "kind": "purchase", "user_id": 7, "created_at": GENERATION}
        storage.enqueue_user_outbox(data, event)

    await storage.update_user_data(prepare)
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(chat_id=42, message_id=10)
    return bot, event["id"]


async def test_navigation_without_a_review_skips_the_unit_of_work(isolated_storage, monkeypatch):
    await seed_user(_user(42))
    update, _ = _callback_update(42, "menu:home")

    def unexpected(*args, **kwargs):
        pytest.fail("ordinary navigation must not touch the database")

    monkeypatch.setattr(SQLiteBackend, "unit_of_work", unexpected)
    monkeypatch.setattr(SQLiteBackend, "connect", unexpected)
    assert await retire_review_card_for_navigation(update) == 0


async def test_navigation_retires_all_matching_references_and_pending_registration(isolated_storage, monkeypatch):
    bot, key = await _queue_review("purchase_request", keep_dead=True)
    with monkeypatch.context() as patch:
        patch.setattr(review_sync, "flood_wait_remaining", lambda: 5)
        assert await outbox.process_outbox(bot) == 1
    assert storage.get_outbox_delivery("user", key, 42)[1]["status"] == "delivered_pending_registration"
    completion = review_completion(scope="access", target_id=7, generation=GENERATION)
    for message_id in (10, 11):
        await review_sync.record_review_delivery(
            bot, completion, 42, SimpleNamespace(chat_id=42, message_id=message_id)
        )
    storage.initialize_storage(isolated_storage)
    update, _ = _callback_update(42, "product:req:requisites:1")
    assert await retire_review_card_for_navigation(update) == 0
    assert storage.review_message_targets(42, 42, 10) == {("outbox", key), ("service", "1"), ("access", "7")}
    update.callback_query.data = "menu:home"
    assert await retire_review_card_for_navigation(update) > 0
    storage.initialize_storage(isolated_storage)
    assert not storage.review_message_targets(42, 42, 10)
    assert storage.review_message_targets(42, 42, 11) == {("access", "7")}
    assert storage.get_outbox_delivery("user", key, 42)[1]["status"] == "delivered"
    assert storage.get_outbox_delivery("user", key, 43)[1]["status"] == "dead_letter"
    bot.edit_message_text.reset_mock()
    assert await outbox.process_outbox(bot) == 0
    await review_sync.sync_service_review_messages(bot, 1)
    bot.edit_message_text.assert_not_awaited()
    bot.send_message.assert_awaited_once()


async def test_review_edit_retry_never_overwrites_a_reused_message(isolated_storage):
    bot, _ = await _queue_review("access_request")
    update, _ = _callback_update(42, "menu:home")

    async def leave_card(**kwargs):
        assert await retire_review_card_for_navigation(update) > 0
        raise TimedOut()

    bot.edit_message_text.side_effect = leave_card
    assert await outbox.process_outbox(bot) == 1
    bot.send_message.assert_awaited_once()
    bot.edit_message_text.assert_awaited_once()
    storage.initialize_storage(isolated_storage)
    assert not storage.review_message_targets(42, 42, 10)
    assert not storage.outbox_snapshot()


@pytest.mark.parametrize("kind", ["access_request", "payment_reported", "renewal_payment_reported"])
async def test_review_send_and_registration_require_current_permissions(isolated_storage, kind):
    bot, key = await _queue_review(kind, keep_dead=True)
    if kind == "access_request":
        await seed_user(_user(42))
    assert await outbox.process_outbox(bot) == 1
    bot.send_message.assert_not_awaited()
    assert storage.get_outbox_delivery("user", key, 42)[1]["status"] == "terminal"
    assert not storage.review_message_targets(42, 42, 10)


async def test_revocation_between_send_and_registration_suppresses_edits(isolated_storage):
    bot, key = await _queue_review("payment_reported", owner=True, keep_dead=True)

    async def demote(**kwargs):
        await seed_user(_admin(42))
        return SimpleNamespace(chat_id=42, message_id=10)

    bot.send_message.side_effect = demote
    assert await outbox.process_outbox(bot) == 1
    bot.edit_message_text.assert_not_awaited()
    assert storage.get_outbox_delivery("user", key, 42)[1]["status"] == "terminal"
    assert not storage.review_message_targets(42, 42, 10)


async def test_pending_registration_after_restart_forgets_a_demoted_owner(isolated_storage, monkeypatch):
    bot, key = await _queue_review("payment_reported", owner=True, keep_dead=True)
    with monkeypatch.context() as patch:
        patch.setattr(review_sync, "flood_wait_remaining", lambda: 5)
        assert await outbox.process_outbox(bot) == 1
    storage.initialize_storage(isolated_storage)
    assert storage.review_message_targets(42, 42, 10) == {("outbox", key), ("service", "1")}

    def demote_and_retry(data):
        data.authorized_users["42"] = _admin(42)
        data.outbox[key]["recipients"]["42"]["next_attempt_at"] = ""

    await storage.update_user_data(demote_and_retry)
    assert await outbox.process_outbox(bot) == 1
    bot.send_message.assert_awaited_once()
    bot.edit_message_text.assert_not_awaited()
    assert storage.get_outbox_delivery("user", key, 42)[1]["status"] == "terminal"
    assert not storage.review_message_targets(42, 42, 10)


async def test_payment_review_stays_owner_only_after_restart(isolated_storage):
    bot, _ = await _queue_review("renewal_payment_reported", owner=True)
    assert await outbox.process_outbox(bot) == 1
    bot.edit_message_text.assert_awaited_once()
    storage.initialize_storage(isolated_storage)
    assert storage.review_message_targets(42, 42, 10) == {("service", "1")}
    await seed_user(_admin(42))
    await review_sync.sync_service_review_messages_for_user(bot, 7)
    bot.edit_message_text.assert_awaited_once()
    assert not storage.review_message_targets(42, 42, 10)


async def test_due_limit_ignores_future_legacy_dates_but_keeps_missing_and_broken_dates(isolated_storage):
    event = storage.make_outbox_event(kind="notice", recipient_ids=[1, 2, 3, 4], payload=message_payload("test"))
    for uid, value in enumerate(("2099-12-01T10:00:00+0300", "2099-12-01T10:00:00-03:00", None, "invalid"), 1):
        event["recipients"][str(uid)]["next_attempt_at"] = value
    await storage.update_user_data(lambda data: storage.enqueue_user_outbox(data, event))
    assert await storage.due_outbox(2) == [("user", event["id"], 3), ("user", event["id"], 4)]


async def test_navigation_also_retires_deferred_edits_after_retry_exhaustion(isolated_storage, monkeypatch):
    from app.messaging.outbox_redrive import redrive_outbox_dead_letters

    bot, key = await _queue_review("purchase_request")
    monkeypatch.setattr(review_sync, "flood_wait_remaining", lambda: 5)
    await storage.update_user_data(lambda d: d.outbox[key]["recipients"]["42"].update(attempts=71))
    assert await outbox.process_outbox(bot) == 1
    assert storage.get_outbox_delivery("user", key, 42)[1]["status"] == "dead_letter"
    assert ("outbox", key) in storage.review_message_targets(42, 42, 10)
    storage.initialize_storage(isolated_storage)
    update, _ = _callback_update(42, "menu:home")
    assert await retire_review_card_for_navigation(update) > 0
    assert not await redrive_outbox_dead_letters("user", key)
    assert not storage.review_message_targets(42, 42, 10)
    bot.send_message.assert_awaited_once()
