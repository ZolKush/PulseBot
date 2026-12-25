"""Telegram batch durability, export concurrency and support notifications."""

import asyncio
import pickle
import sqlite3
import threading
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.ext import CallbackQueryHandler, ExtBot

from app import storage
from app.bot.persistence_import import import_legacy_pickle
from app.bot.persistence_sqlite import SQLitePersistence
from app.tickets import notifications
from app.tickets.reply_handlers import ticket_user_reply_text
from app.tickets.transfer_handlers import _transfer_ticket
from app.users.admin import export_handlers
from tests.product_support import _admin, _callback_update, _user, seed_user


def _persistence(path):
    persistence = SQLitePersistence(path)
    persistence.set_bot(ExtBot("123:LOCAL_ONLY"))
    return persistence


@pytest.mark.asyncio
async def test_ptb_combines_writes_in_order_and_skips_identical_payloads(tmp_path, monkeypatch):
    database = tmp_path / "telegram.sqlite3"
    ptb = _persistence(database)
    assert not database.exists()
    statements = []
    original = ptb._open

    def trace():
        connection = original()
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(ptb, "_open", trace)
    await asyncio.gather(ptb.get_bot_data(), ptb.get_chat_data(), ptb.get_user_data())
    assert sum(sql.startswith("CREATE TABLE") for sql in statements) == 3
    statements.clear()
    await asyncio.gather(
        *(ptb.update_user_data(uid, {"uid": uid}) for uid in range(100)),
        ptb.drop_user_data(1),
        ptb.update_user_data(1, {"bot": ptb.bot}),
        ptb.update_chat_data(1, {"flag": True}),
        ptb.drop_chat_data(1),
        ptb.update_conversation("ticket", (1, 1), 2),
        ptb.update_conversation("ticket", (1, 1), None),
        ptb.update_conversation("product", (2, 2), 3),
        ptb.update_bot_data({"version": 1}),
        ptb.update_callback_data(([], {"key": "value"})),
    )
    await ptb.flush()
    assert sum(sql.startswith("COMMIT") for sql in statements) == 2
    assert not any(sql.startswith("CREATE TABLE") for sql in statements)
    with closing(sqlite3.connect(database)) as conn:
        for table in ("telegram_data", "telegram_conversations"):
            conn.execute(
                f"CREATE TRIGGER reject_update_{table} BEFORE UPDATE ON {table} "
                "BEGIN SELECT RAISE(ABORT, 'unexpected rewrite'); END"
            )
    await asyncio.gather(ptb.update_bot_data({"version": 1}), ptb.update_conversation("product", (2, 2), 3))
    restarted = _persistence(database)
    users = await restarted.get_user_data()
    assert len(users) == 100
    assert users[1]["bot"] is restarted.bot
    assert await restarted.get_chat_data() == {}
    assert await restarted.get_conversations("ticket") == {}
    assert await restarted.get_conversations("product") == {(2, 2): 3}
    assert await restarted.get_callback_data() == ([], {"key": "value"})
    assert await restarted.get_bot_data() == {"version": 1}


@pytest.mark.asyncio
async def test_ptb_batch_rolls_back_for_all_callers_and_later_writes_still_work(tmp_path):
    database = tmp_path / "telegram.sqlite3"
    source = pickle.dumps({"user_data": {1: {"old": True}}, "chat_data": {}, "conversations": {}})
    assert import_legacy_pickle(database, source)
    assert not import_legacy_pickle(database, source)
    ptb = _persistence(database)
    with closing(sqlite3.connect(database)) as conn:
        conn.execute(
            "CREATE TRIGGER reject_chat BEFORE INSERT ON telegram_data WHEN NEW.kind='chat' "
            "BEGIN SELECT RAISE(ABORT, 'test failure'); END"
        )
    results = await asyncio.gather(
        ptb.drop_user_data(1), ptb.update_chat_data(1, {}), ptb.update_bot_data({"x": 1}), return_exceptions=True
    )
    assert all(isinstance(error, sqlite3.IntegrityError) for error in results)
    assert await ptb.get_user_data() == {1: {"old": True}}
    assert await ptb.get_bot_data() == {}
    await ptb.update_bot_data({"x": 2})
    assert await ptb.get_bot_data() == {"x": 2}


@pytest.mark.asyncio
async def test_ptb_cancellation_and_flush_wait_for_pending_commits(tmp_path, monkeypatch):
    ptb = _persistence(tmp_path / "telegram.sqlite3")
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    commit = ptb._commit_batch

    def delayed(changes):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        commit(changes)

    monkeypatch.setattr(ptb, "_commit_batch", delayed)
    first = asyncio.create_task(ptb.update_user_data(1, {"value": 1}))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        second = asyncio.create_task(ptb.update_user_data(1, {"value": 2}))
        flush = asyncio.create_task(ptb.flush())
        for _ in range(2):
            first.cancel()
            await asyncio.sleep(0)
        assert not first.done() and not second.done() and not flush.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    await flush
    assert await ptb.get_user_data() == {1: {"value": 2}}
    await second


@pytest.mark.asyncio
async def test_export_is_nonblocking_single_and_rechecks_owner(isolated_storage, monkeypatch):
    from app.bot.application import build_application

    handler = next(
        h
        for h in build_application().handlers[0]
        if isinstance(h, CallbackQueryHandler) and h.callback is export_handlers.export_clients_xlsx_cb
    )
    assert handler.block is False
    await seed_user(_admin(1, admin_level="owner"))
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    calls = []

    def build(*args, **kwargs):
        calls.append(1)
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return b"synthetic", 1, 0

    monkeypatch.setattr(export_handlers, "build_client_workbook", build)
    first, context = _callback_update(1, "users:export:xlsx")
    export = asyncio.create_task(handler.callback(first, context))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        duplicate, _ = _callback_update(1, "users:export:xlsx")
        await handler.callback(duplicate, context)
        duplicate.callback_query.answer.assert_awaited_once_with("Выгрузка уже выполняется.")
        await seed_user(_admin(1))
    finally:
        release.set()
    await export
    assert len(calls) == 1
    context.bot.send_document.assert_not_awaited()
    await seed_user(_admin(1, admin_level="owner"))
    await handler.callback(first, context)
    context.bot.send_document.assert_awaited_once()


async def _seed_ticket():
    await seed_user(_user(42))
    for uid in (1, 2):
        await seed_user(_admin(uid))

    def add(data):
        data.tickets_seq = 1
        data.tickets["1"] = {
            "id": 1,
            "status": "in_progress",
            "assignee_id": 1,
            "user_id": 42,
            "user_reply_allowed": True,
            "messages": [{"sender_role": "user", "attachment": {"type": "photo", "file_id": str(i)}} for i in range(4)],
        }

    await storage.update_important_data(add)


def _files(kind):
    return [event["payload"]["file_id"] for _, event in storage.outbox_snapshot() if event["kind"] == kind]


@pytest.mark.asyncio
async def test_orphan_release_skips_idle_rechecks_staff_and_sends_only_text(isolated_storage, monkeypatch):
    from app.tickets import jobs

    await _seed_ticket()
    with monkeypatch.context() as patch:
        transaction = AsyncMock()
        patch.setattr(jobs, "update_important_data", transaction)
        await jobs.release_orphaned_tickets(None)
        transaction.assert_not_awaited()
    await seed_user(_admin(1, access_state="blocked"))

    async def restore_before_update(callback):
        await seed_user(_admin(1))
        return await storage.update_important_data(callback)

    with monkeypatch.context() as patch:
        patch.setattr(jobs, "update_important_data", restore_before_update)
        await jobs.release_orphaned_tickets(None)
    assert storage.get_ticket_copy(1)["assignee_id"] == 1
    await seed_user(_admin(1, access_state="blocked"))
    await jobs.release_orphaned_tickets(None)
    assert storage.get_ticket_copy(1)["assignee_id"] is None
    assert sorted(event["kind"] for _, event in storage.outbox_snapshot()) == [
        "ticket_orphaned_admin",
        "ticket_orphaned_user",
    ]


@pytest.mark.asyncio
async def test_ticket_replies_transfer_and_replay_select_the_expected_files(isolated_storage, monkeypatch):
    await _seed_ticket()
    update, context = _callback_update(42)
    update.callback_query = None
    message = update.effective_message
    message.text, message.photo, message.document = "Текст", [], None
    context.user_data["ticket_reply_ticket_id"] = 1
    await ticket_user_reply_text(update, context)
    assert not _files("ticket_user_reply_attachment")
    message.photo = [SimpleNamespace(file_id="4")]
    context.user_data["ticket_reply_ticket_id"] = 1
    await ticket_user_reply_text(update, context)
    assert _files("ticket_user_reply_attachment") == ["4"]
    await _transfer_ticket(1, 1, 2, "Поддержка")
    assert _files("ticket_transferred_assignee_attachment") == ["2", "3", "4"]
    await notifications.queue_ticket_attachments(1, 42)
    assert _files("ticket_view_attachment") == ["0", "1", "2", "3", "4"]
    await storage.update_important_data(lambda data: data.tickets["1"].update(messages=[{"text": "Текст"}]))
    transaction = AsyncMock()
    monkeypatch.setattr(notifications, "update_important_data", transaction)
    await notifications.queue_ticket_attachments(1, 42)
    transaction.assert_not_awaited()
