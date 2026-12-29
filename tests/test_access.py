"""Core admission, authorization, privacy and support flows."""

import asyncio
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from telegram import Update
from telegram.error import BadRequest, TimedOut
from telegram.ext import ApplicationHandlerStop

from app import storage
from app.access import captcha, commands, request_handlers
from app.administration.notifications import change_preferences, notifications_cb
from app.bot import error_notifications, ui
from app.bot.application import build_application
from app.bot.error_notifications import ErrorReporter
from app.bot.guards import StaffAccessLost
from app.constants import OUTBOX_KIND_SERVER_PROBLEM
from app.messaging.outbox import process_outbox
from app.messaging.preferences import allowed
from app.persistence import SQLiteBackend
from app.tickets.operations import TicketFlowError, create_ticket
from app.tickets.user_handlers import _queue_created
from app.users.admin.export_handlers import export_clients_xlsx_cb
from tests.product_support import _admin, _callback_update, _user, seed_user


@pytest.mark.asyncio
async def test_help_repeated_or_deleted_panel_and_ambiguous_edit(isolated_storage, monkeypatch):
    await seed_user(_user(42))
    update, context = _callback_update(42, "menu:help")
    message = update.effective_message
    message.edit_text = AsyncMock(
        side_effect=[
            BadRequest("Message is not modified"),
            BadRequest("Message to edit not found"),
            TimedOut(),
            BadRequest("Can't parse entities"),
        ]
    )
    track = AsyncMock()
    monkeypatch.setattr("app.bot.menu.record_navigation_result", track)
    await commands.cmd_help(update, context)
    message.reply_text.assert_not_awaited()
    track.assert_awaited_once_with(update, message)
    await commands.cmd_help(update, context)
    message.reply_text.assert_awaited_once()
    track.assert_awaited_with(update, message.reply_text.return_value)
    for error in (TimedOut, BadRequest):
        with pytest.raises(error):
            await commands.cmd_help(update, context)
    assert update.callback_query.answer.await_count == 4
    assert message.reply_text.await_count == 1 and track.await_count == 2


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
    assert storage.ticket_page(1, 0, 10)[0].total == 1


@pytest.mark.asyncio
async def test_staff_settings_owner_override_pause_and_restart(isolated_storage, monkeypatch):
    await seed_user(_admin(1, admin_level="owner"))
    await seed_user(_admin(2, staff_title="maintenance_engineer"))
    await seed_user(_admin(3))
    update, ctx = _callback_update(1, "pref:2:off_errors")
    await notifications_cb(update, ctx)
    buttons = update.callback_query.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
    assert any("Ошибки бота" in b.text and b.callback_data == "pref:2:on_errors" for row in buttons for b in row)
    assert not allowed(storage.get_user_meta_copy(2), "bot_error", {})
    assert await change_preferences(2, 2, "on_errors") == "home"
    with pytest.raises(StaffAccessLost):
        await change_preferences(2, 1, "off_zabbix")
    with pytest.raises(ValueError):
        await change_preferences(3, 3, "off_offer")
    for action in ("pref:0:home", "pref:staff:0", "pref:2:z", "pref:2:off_z4", "pref:2:except_8"):
        update, ctx = _callback_update(1, action)
        await notifications_cb(update, ctx)
        args = update.callback_query.edit_message_text.await_args
        assert all(
            len(b.callback_data.encode()) <= 64 for row in args.kwargs["reply_markup"].inline_keyboard for b in row
        )
    storage.initialize_storage(isolated_storage)
    meta = storage.get_user_meta_copy(2)
    assert storage.get_user_meta_copy(1).get("notification_preferences") is None
    assert not allowed(meta, OUTBOX_KIND_SERVER_PROBLEM, {"severity": 2})
    assert allowed(meta, OUTBOX_KIND_SERVER_PROBLEM, {"severity": 5})
    assert allowed(meta, "incident_recovery", {})
    assert not allowed(meta, "bot_error", {})
    assert not allowed(meta, "maintenance_started", {"urgency": "urgent"})
    assert allowed(meta, "ticket_transferred_assignee_attachment", {})
    assert allowed(meta, "ticket_user_reply", {})
    assert allowed(meta, "access_request", {})
    with monkeypatch.context() as patch:
        patch.setattr(time, "time", lambda: meta["notification_preferences"]["until"] + 1)
        assert allowed(meta, OUTBOX_KIND_SERVER_PROBLEM, {"severity": 2})
        assert not allowed(meta, OUTBOX_KIND_SERVER_PROBLEM, {"severity": 4})
    await change_preferences(2, 2, "full_1")
    assert not allowed(storage.get_user_meta_copy(2), "incident_recovery", {})
    await change_preferences(1, 2, "reset")
    await change_preferences(2, 2, "important")
    meta = storage.get_user_meta_copy(2)
    assert allowed(meta, "bot_error", {}) and not allowed(meta, "bot_error", {"owner_only": True})
    assert allowed(meta, "maintenance_extended", {"urgency": "urgent"})
    assert not allowed(meta, "maintenance_extended", {"urgency": "planned"})
    assert not allowed(meta, "ticket_created_admin", {"urgency": "p3"})
    await change_preferences(2, 2, "off_zabbix")
    meta = storage.get_user_meta_copy(2)
    assert not allowed(meta, "incident_offer", {})
    assert allowed(meta, "incident_open", {})
    assert not allowed(meta, OUTBOX_KIND_SERVER_PROBLEM, {"severity": 5})
    assert (
        SQLiteBackend(isolated_storage).inspect().data("audit.events")[-1]["action"]
        == "notification_preferences_changed"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_active", [True, False])
async def test_ticket_fallback_and_attachment_privacy(isolated_storage, owner_active):
    await seed_user(_admin(1, admin_level="owner"))
    await seed_user(_admin(2))
    await seed_user(_user(42))
    await change_preferences(2, 2, "off_p3")
    await change_preferences(1, 1, "full_24")
    created = await create_ticket(
        user_id=42,
        user_name="User",
        user_username=None,
        subject="Тема",
        urgency="p3",
        text="Фото",
        attachment={"type": "photo", "file_id": "demo"},
        outbox_builder=_queue_created,
    )
    assert created["id"] and storage.ticket_page(1, 0, 10)[1]["unpicked"] == 1
    if not owner_active:
        await seed_user(_admin(1, admin_level="owner", access_state="logged_out"))
    bot = AsyncMock()
    await process_outbox(bot)
    expected = [1, 42] if owner_active else [42]
    assert [call.kwargs["chat_id"] for call in bot.send_message.await_args_list] == expected
    assert [call.kwargs["chat_id"] for call in bot.send_photo.await_args_list] == ([1] if owner_active else [])


@pytest.mark.asyncio
async def test_last_ticket_recipient_pauses_after_enqueue(isolated_storage):
    await seed_user(_admin(1, admin_level="owner"))
    await seed_user(_admin(2))
    await seed_user(_user(42))
    await change_preferences(1, 1, "off_new")
    await create_ticket(
        user_id=42,
        user_name="User",
        user_username=None,
        subject="Тема",
        urgency="p1",
        text="Фото",
        attachment={"type": "photo", "file_id": "demo"},
        outbox_builder=_queue_created,
    )
    await change_preferences(2, 2, "full_1")
    bot = AsyncMock()
    await process_outbox(bot)
    storage.initialize_storage(isolated_storage)
    await process_outbox(bot)
    assert sorted(call.kwargs["chat_id"] for call in bot.send_message.await_args_list) == [1, 42]
    assert [call.kwargs["chat_id"] for call in bot.send_photo.await_args_list] == [1]
    assert not storage.outbox_snapshot()


@pytest.mark.asyncio
async def test_error_reports_correlate_and_redact_input_and_filter_recipients(isolated_storage, caplog):
    await seed_user(_admin(1, admin_level="owner"))
    await seed_user(_admin(2))
    await seed_user(_admin(3))
    await seed_user(_user(42))
    await change_preferences(3, 3, "off_errors")
    update, ctx = _callback_update(42, "ticket:open:private-data")
    reporter = ErrorReporter()
    try:
        try:
            raise ValueError("private message")
        except ValueError:
            ui.clip_text("private message", limit="invalid")
    except TypeError as exc:
        ctx.error = exc
    with caplog.at_level(logging.ERROR, logger="maint-bot"):
        await reporter.on_error(update, ctx)
    record = next(r for r in caplog.records if getattr(r, "action", "") == "ticket_open")
    assert record.user_id == 42 and record.section == "Tickets"
    assert record.error_id.startswith("ERR-") and "ValueError" in record.trace
    assert "private" not in repr(record.__dict__)
    send = ctx.bot.send_message
    assert {call.kwargs["chat_id"] for call in send.await_args_list} == {1, 2}
    text = send.await_args.kwargs["text"]
    assert all(word in text for word in (record.error_id, "Тикеты", "TypeError", "Telegram ID", "42", "text_limits.py"))
    assert "private" not in text
    update.effective_message.reply_text.assert_not_awaited()

    for source in ("button", "command", "job"):
        send.reset_mock()
        update.callback_query = SimpleNamespace(data="rw:confirm:private-data") if source == "button" else None
        update.effective_message.text = "/remnawave name private-data"
        ctx.job = SimpleNamespace(name="remnawave_sync") if source == "job" else None
        await reporter.on_error(None if ctx.job else update, ctx)
        send.assert_awaited_once()
        assert send.await_args.kwargs["chat_id"] == 1
        text = send.await_args.kwargs["text"]
        assert "RemnaWave" in text and "private" not in text
        if ctx.job:
            assert "remnawave_sync" in text and "Telegram ID" not in text
    await change_preferences(1, 1, "except_1")
    send.reset_mock()
    ctx.error = KeyError("private")
    await reporter.on_error(None, ctx)
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_simultaneous_errors_repeats_and_separate_overflow_summaries(isolated_storage, monkeypatch, caplog):
    await seed_user(_admin(1, admin_level="owner"))
    await seed_user(_admin(2))
    now = 0
    monkeypatch.setattr(error_notifications, "time", SimpleNamespace(monotonic=lambda: now))
    reporter = ErrorReporter()
    update, ctx = _callback_update(42)
    ctx.error = ValueError()
    send = ctx.bot.send_message
    await asyncio.gather(*(reporter.on_error(update, ctx) for _ in range(4)))
    assert send.await_count == 2
    first = send.await_args.kwargs["text"]
    for error in (KeyError(), LookupError(), RuntimeError(), IndexError(), TimeoutError()):
        ctx.error = error
        await reporter.on_error(None, ctx)
    assert send.await_count == 10
    update.callback_query.data = "rw:sync"
    await reporter.on_error(update, ctx)
    codes = [record.error_id for record in caplog.records if hasattr(record, "error_id")]
    assert len(codes) == 10 and codes[0] in first
    now = 61
    send.reset_mock()
    await reporter.flush(ctx)
    assert send.await_count == 3
    for call in send.await_args_list:
        assert "Дополнительных ошибок · 1" in call.kwargs["text"]
        if call.kwargs["chat_id"] == 2:
            assert codes[-1] not in call.kwargs["text"]
    assert any(codes[-1] in call.kwargs["text"] for call in send.await_args_list)
    await change_preferences(2, 2, "full_1")
    send.reset_mock()
    now = 301
    await reporter.flush(ctx)
    await reporter.flush(ctx)
    send.assert_awaited_once()
    assert send.await_args.kwargs["chat_id"] == 1
    assert "Повторов · 3" in send.await_args.kwargs["text"]
    assert codes[0] in send.await_args.kwargs["text"] and codes[3] in send.await_args.kwargs["text"]
    await change_preferences(2, 2, "resume")
    await reporter.flush(ctx)
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_error_delivery_rechecks_after_wait_and_does_not_recurse(isolated_storage, monkeypatch):
    await seed_user(_admin(1))
    started, release = asyncio.Event(), asyncio.Event()

    async def wait():
        started.set()
        await release.wait()

    monkeypatch.setattr(error_notifications, "wait_flood_gate", wait)
    reporter = ErrorReporter()
    update, ctx = _callback_update(42)
    ctx.error = RuntimeError("private message")
    task = asyncio.create_task(reporter.on_error(update, ctx))
    await asyncio.wait_for(started.wait(), 2)
    await change_preferences(1, 1, "off_errors")
    release.set()
    await task
    ctx.bot.send_message.assert_not_awaited()
    await change_preferences(1, 1, "on_errors")
    ctx.error = TimeoutError()
    ctx.bot.send_message.side_effect = TimeoutError()
    await reporter.on_error(None, ctx)
    await reporter.on_error(None, ctx)
    ctx.bot.send_message.assert_awaited_once()
    assert "Получение обновлений" in ctx.bot.send_message.await_args.kwargs["text"]


@pytest.mark.asyncio
async def test_ptb_routes_errors_from_updates_and_background_jobs(isolated_storage, monkeypatch):
    await seed_user(_admin(1, admin_level="owner"))
    await seed_user(_admin(2))
    app = build_application()
    send = AsyncMock()
    monkeypatch.setattr(type(app.bot), "send_message", send)
    user = {"id": 42, "first_name": "Test", "is_bot": False}
    message = {"message_id": 1, "date": 1, "chat": {"id": 42, "type": "private"}, "from": user}
    update = Update.de_json({"update_id": 1, "message": dict(message, text="private input")}, app.bot)
    await app.process_error(update, RuntimeError("private text"))
    assert send.await_count == 2
    text = send.await_args.kwargs["text"]
    assert "Обработка сообщения" in text and "42" in text and "private" not in text
    send.reset_mock()
    job = app.job_queue.run_once(AsyncMock(), when=60, name="remnawave_queue")
    await app.process_error(None, ValueError(), job=job)
    send.assert_awaited_once()
    assert send.await_args.kwargs["chat_id"] == 1
    assert "remnawave_queue" in send.await_args.kwargs["text"]
