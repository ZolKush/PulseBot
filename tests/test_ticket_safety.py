import asyncio
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from telegram.ext import ConversationHandler

from app import storage
from app.config import TZ
from app.tickets import user_handlers, views
from app.tickets.history import MAX_TICKET_MESSAGES_STORED, _append_ticket_message
from app.tickets.operations import TicketFlowError, _build_ticket_record, create_ticket, monthly_ticket_reset_at
from app.tickets.views import _format_ticket_for_admin, _format_ticket_for_user, _ticket_admin_kb
from tests.product_support import _admin, _callback_update, _user


def test_monthly_quota_uses_creation_time_in_bot_timezone() -> None:
    month_start = datetime(2027, 12, 1, tzinfo=TZ)
    start_utc = month_start.astimezone(timezone.utc)
    tickets = {
        "1": {"user_id": "42", "status": "closed", "created_at": (start_utc - timedelta(seconds=1)).isoformat()},
        "2": {"user_id": 71, "status": "closed", "created_at": month_start.isoformat()},
        "3": {"user_id": 42, "status": "closed", "created_at": "legacy-unknown"},
    }
    assert monthly_ticket_reset_at(tickets, user_id=42, limit=1, now=month_start) is None

    tickets["4"] = {"user_id": 42, "status": "closed", "created_at": start_utc.strftime(" %Y-%m-%dT%H:%M:%SZ ")}
    assert monthly_ticket_reset_at(tickets, user_id=42, limit=1, now=month_start) == datetime(2028, 1, 1, tzinfo=TZ)
    assert monthly_ticket_reset_at(tickets, user_id=42, limit=None, now=month_start) is None
    assert monthly_ticket_reset_at(tickets, user_id=42, limit=1, now=datetime(2028, 1, 1, tzinfo=TZ)) is None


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
async def test_monthly_quota_rechecked_on_confirmation_and_clearable(isolated_storage: None) -> None:
    await storage.upsert_user_meta(1, _admin(1))
    await storage.upsert_user_meta(42, _user(42))
    ticket = await _create_test_ticket()
    await storage.update_important_data(lambda config: config.tickets[str(ticket["id"])].update(status="closed"))

    # The first form opened while the user had an unlimited quota.
    await storage.upsert_user_meta(42, _user(42, monthly_ticket_limit=1))
    update, context = _callback_update(42, "ticket:send")
    context.user_data.update(ticket_subject="Новая проблема", ticket_urgency="p3", ticket_text="Описание проблемы")
    assert await user_handlers.ticket_confirm(update, context) == ConversationHandler.END
    assert "Месячный лимит тикетов исчерпан" in update.callback_query.edit_message_text.await_args.args[0]
    assert context.user_data == {}
    assert len(storage.get_all_tickets_snapshot()) == 1
    assert storage.outbox_snapshot() == []

    update, context = _callback_update(42, "menu:ticket")
    assert await user_handlers.ticket_start(update, context) == ConversationHandler.END
    assert "Новый тикет можно создать с" in update.callback_query.edit_message_text.await_args.args[0]

    await storage.upsert_user_meta(42, _user(42))
    assert (await _create_test_ticket())["id"] == 2
    with pytest.raises(TicketFlowError, match="open_ticket_exists"):
        await _create_test_ticket()


@pytest.mark.asyncio
async def test_concurrent_confirmations_keep_single_open_ticket(isolated_storage: None) -> None:
    await storage.upsert_user_meta(42, _user(42, monthly_ticket_limit=1))
    results = await asyncio.gather(_create_test_ticket(), _create_test_ticket(), return_exceptions=True)
    assert sum(isinstance(result, dict) for result in results) == 1
    assert [str(result) for result in results if isinstance(result, Exception)] == ["open_ticket_exists"]
    assert len(storage.get_all_tickets_snapshot()) == 1


def test_ticket_history_retains_initial_message_when_trimmed() -> None:
    ticket = _build_ticket_record(
        1,
        user_id=42,
        user_name="user",
        user_username=None,
        subject="subject",
        urgency="p3",
        text="initial report",
    )
    for index in range(MAX_TICKET_MESSAGES_STORED + 10):
        ticket = _append_ticket_message(
            ticket,
            sender_role="admin",
            sender_id=1,
            sender_name="admin",
            text=f"reply {index}",
            kind="reply",
        )

    assert len(ticket["messages"]) == MAX_TICKET_MESSAGES_STORED
    assert ticket["messages"][0]["kind"] == "initial"
    assert ticket["messages"][-1]["text"] == f"reply {MAX_TICKET_MESSAGES_STORED + 9}"


def test_malformed_legacy_ticket_does_not_break_admin_view() -> None:
    ticket = {
        "id": "bad",
        "user_id": "bad",
        "assignee_id": "bad",
        "subject": "&" * 5000,
        "messages": [{"sender_name": "x" * 5000, "text": "&" * 5000}],
    }

    text = _format_ticket_for_admin(ticket, 1)
    keyboard = _ticket_admin_kb(ticket, 1)

    assert len(text) < 4096
    assert keyboard.inline_keyboard


@pytest.mark.parametrize(
    ("assignee", "can_take"),
    [(None, True), (_user(42), True), (_admin(42, access_state="blocked"), True), (_admin(42), False)],
)
def test_reassignment_button_checks_only_current_assignee(monkeypatch, assignee, can_take):
    looked_up = []

    def lookup(uid):
        looked_up.append(uid)
        return assignee

    monkeypatch.setattr(views, "get_user_meta_copy", lookup)
    keyboard = _ticket_admin_kb({"id": 7, "status": "in_progress", "assignee_id": 42}, 1)
    callbacks = {button.callback_data for row in keyboard.inline_keyboard for button in row}
    assert ("ticket:take:7" in callbacks) == can_take
    assert looked_up == [42]


def test_legacy_staff_identity_is_hidden_from_user_ticket_history() -> None:
    ticket = _build_ticket_record(
        1,
        user_id=42,
        user_name="user",
        user_username=None,
        subject="subject",
        urgency="p3",
        text="initial report",
    )
    ticket["assignee_id"] = 100
    ticket["assignee_name"] = "Real Legacy Admin"
    ticket["messages"].append(
        {
            "ts": ticket["created_at"],
            "sender_role": "admin",
            "sender_id": 100,
            "sender_name": "Real Legacy Admin",
            "text": "legacy reply",
            "kind": "reply",
        }
    )

    text = _format_ticket_for_user(ticket)

    assert "Real Legacy Admin" not in text
    assert "Техническая поддержка" in text


@pytest.mark.asyncio
async def test_ticket_creation_log_does_not_include_private_subject(
    isolated_storage: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_subject = "incident SECRET-SUBJECT-42"
    context = SimpleNamespace(
        user_data={
            "ticket_subject": secret_subject,
            "ticket_urgency": "p1",
            "ticket_text": "Detailed incident description",
        }
    )

    class Query:
        data = "ticket:send"

        async def answer(self, *_args, **_kwargs):
            return None

        async def edit_message_text(self, *_args, **_kwargs):
            return None

    update = SimpleNamespace(
        callback_query=Query(),
        effective_user=SimpleNamespace(
            id=42,
            username="tester",
            first_name="Test",
            last_name="User",
        ),
    )

    async def fake_create_ticket(**_kwargs):
        return {"id": 7}

    monkeypatch.setattr(user_handlers, "authorized_ids", lambda **_kwargs: [1])
    monkeypatch.setattr(user_handlers, "create_ticket", fake_create_ticket)
    caplog.set_level(logging.INFO, logger="maint-bot")

    await user_handlers.ticket_confirm.__wrapped__(update, context)

    assert secret_subject not in caplog.text
    assert f"subject_len={len(secret_subject)}" in caplog.text
