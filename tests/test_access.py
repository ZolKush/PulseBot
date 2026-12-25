"""Core admission, authorization, privacy and support flows."""

import asyncio
from urllib.parse import parse_qs, urlsplit

import pytest
from telegram.ext import ApplicationHandlerStop

from app import storage
from app.access import captcha, commands, request_handlers
from app.persistence import SQLiteBackend
from app.tickets.operations import TicketFlowError, create_ticket
from app.users.admin.export_handlers import export_clients_xlsx_cb
from tests.product_support import _admin, _callback_update, _user, seed_user


@pytest.mark.asyncio
async def test_captcha_is_single_use_and_does_not_grant_access(captcha_storage):
    update, context = _callback_update(42)
    update.callback_query = None
    update.effective_message.text = "/start"
    with pytest.raises(ApplicationHandlerStop):
        await captcha.captcha_guard(update, context)
    markup = update.effective_message.reply_text.await_args.kwargs["reply_markup"]
    button = next(b for row in markup.inline_keyboard for b in row if b.web_app)
    session = parse_qs(urlsplit(button.web_app.url).query)["session"][0]
    assert not await storage.captcha_claim(43, session, "answer")
    assert await storage.captcha_claim(42, session, "answer")
    assert await storage.captcha_finish(42, session, "answer", success=True)
    assert not await storage.captcha_claim(42, session, "again")
    await captcha.captcha_guard(update, context)
    assert storage.get_user_meta_copy(42) is None


@pytest.mark.asyncio
async def test_registration_requires_staff_approval(isolated_storage):
    await seed_user(_admin(1))
    await seed_user(_user(2))
    await request_handlers.access_request_cb(*_callback_update(42))
    assert storage.get_user_meta_copy(42)["access_state"] == "pending"
    await request_handlers.access_review_cb(*_callback_update(2, "access:approve:42"))
    assert not storage.get_user_meta_copy(42)["enabled"]
    await request_handlers.access_review_cb(*_callback_update(1, "access:approve:42"))
    assert storage.get_user_meta_copy(42)["enabled"]


@pytest.mark.asyncio
async def test_only_one_owner_can_claim_privileges(isolated_storage, monkeypatch):
    monkeypatch.setattr(commands, "OWNER_PASSWORD", "owner-password-for-test")
    for uid in (1, 2):
        await seed_user(_admin(uid))
        update, context = _callback_update(uid)
        update.callback_query = None
        update.effective_message.text = "/owner owner-password-for-test"
        await commands.cmd_owner(update, context)
        update.effective_message.delete.assert_awaited_once()
    assert storage.get_user_meta_copy(1)["admin_level"] == "owner"
    assert storage.get_user_meta_copy(2)["admin_level"] == "admin"


@pytest.mark.asyncio
async def test_only_owner_can_export_user_data(isolated_storage):
    await seed_user(_admin(1, admin_level="owner"))
    await seed_user(_admin(2))
    update, context = _callback_update(2, "users:export:xlsx")
    await export_clients_xlsx_cb(update, context)
    context.bot.send_document.assert_not_awaited()
    update, context = _callback_update(1, "users:export:xlsx")
    await export_clients_xlsx_cb(update, context)
    context.bot.send_document.assert_awaited_once()
    assert context.bot.send_document.await_args.kwargs["chat_id"] == 1
    assert SQLiteBackend(isolated_storage).inspect().data("audit.events")[-1]["action"] == "clients_exported"


async def _create_test_ticket() -> dict:
    return await create_ticket(
        user_id=42,
        user_name="User 42",
        user_username=None,
        subject="Проверка",
        urgency="p3",
        text="Описание проблемы",
        attachment=None,
        outbox_builder=lambda _config, _ticket: None,
    )


@pytest.mark.asyncio
async def test_only_approved_users_can_open_one_ticket_at_a_time(isolated_storage):
    with pytest.raises(TicketFlowError, match="access_denied"):
        await _create_test_ticket()
    await seed_user(_user(42))
    results = await asyncio.gather(_create_test_ticket(), _create_test_ticket(), return_exceptions=True)
    assert sum(isinstance(result, dict) for result in results) == 1
    assert [str(error) for error in results if isinstance(error, TicketFlowError)] == ["open_ticket_exists"]
    assert len(storage.ticket_summaries_snapshot()) == 1


@pytest.mark.asyncio
async def test_legacy_cfg_uses_button_id_and_revoked_admin_cannot_write(isolated_storage):
    from app.administration.operations import change_support_email
    from app.bot.guards import StaffAccessLost
    from app.users.admin.list_handlers import users_pick
    from app.users.admin.operations import update_nickname

    owner = _admin(1, admin_level="owner")
    await seed_user(owner)
    await seed_user(_user(42))
    update, context = _callback_update(1, "users:cfg:42")
    context.user_data["selected_uid"] = 1
    await users_pick(update, context)
    assert context.user_data["selected_uid"] == 42
    update.callback_query.edit_message_text.assert_awaited_once()
    await seed_user(_admin(1, admin_level="owner", access_state="logged_out"))
    before = SQLiteBackend(isolated_storage).inspect()
    with pytest.raises(StaffAccessLost):
        await update_nickname(target_user_id=42, nickname="changed", actor_id=1)
    with pytest.raises(StaffAccessLost):
        await change_support_email(actor=owner, email="team@example.test")
    assert SQLiteBackend(isolated_storage).inspect() == before


@pytest.mark.asyncio
async def test_ticket_confirmation_and_transfer_preserve_history_and_recheck_staff(isolated_storage):
    from unittest.mock import AsyncMock

    from app.tickets.admin_handlers import ticket_take_cb
    from app.tickets.transfer_handlers import ticket_transfer_to_cb
    from app.tickets.user_handlers import ticket_confirm

    await seed_user(_user(42))
    update, context = _callback_update(42, "ticket:send")
    details = {"ticket_subject": "Тест", "ticket_text": "Описание проблемы", "ticket_urgency": "p3"}
    context.user_data.update(details)
    await ticket_confirm(update, context)
    assert storage.ticket_summaries_snapshot() == {}
    assert storage.outbox_snapshot() == []
    await seed_user(_admin(1))
    await seed_user(_admin(2))
    context.user_data.update(details)
    await ticket_confirm(update, context)
    assert "ticket_send_in_progress" not in context.user_data
    assert "messages" not in storage.ticket_summaries_snapshot()["1"]
    await ticket_take_cb(*_callback_update(1, "ticket:take:1"))
    assert storage.get_ticket_copy(1)["assignee_id"] == 1
    update, context = _callback_update(1, "ticket:transfer_to:1:2")
    update.effective_message.edit_text = AsyncMock()
    await seed_user(_admin(2, access_state="logged_out"))
    await ticket_transfer_to_cb(update, context)
    assert storage.get_ticket_copy(1)["assignee_id"] == 1
    await seed_user(_admin(2))
    await ticket_transfer_to_cb(update, context)
    storage.initialize_storage(isolated_storage)
    ticket = storage.get_ticket_copy(1)
    assert ticket["assignee_id"] == 2
    assert ticket["messages"][-1]["kind"] == "transfer"
    assert ticket["messages"][0]["text"] == details["ticket_text"]
    assert any(event["kind"] == "ticket_transferred_assignee" for _, event in storage.outbox_snapshot())
