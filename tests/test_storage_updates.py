"""Regression checks for row-local writes, derived indexes and restart consistency."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest

from app import storage
from app.config import TZ
from app.messaging.outbox_state import recipient_state
from app.messaging.payloads import message_payload
from app.persistence import SQLiteBackend, sqlite_backend, sqlite_records
from app.persistence.errors import CommittedTransactionError, SchemaError, StorageConflictError
from app.subscriptions.requests import lifecycle, state
from app.subscriptions.requests.operations import create_request
from app.users.views import users_list_kb
from tests.product_support import _admin, _user

pytestmark = pytest.mark.asyncio


def _ticket(tid, **extra):
    return {"id": tid, "user_id": 42, "messages": [{"text": "first"}, {"text": "second"}], **extra}


def _request(rid, **extra):
    return {"id": rid, "user_id": 42, "kind": "purchase", "status": "pending", **extra}


async def test_single_changes_serialize_only_affected_rows_and_detach_results(isolated_storage, monkeypatch):
    def profiles(data):
        for i in range(1, 51):
            data.authorized_users[str(i)] = _user(i)
            data.service_requests[str(i)] = _request(i)

    await storage.update_user_data(profiles)
    await storage.update_important_data(lambda d: d.tickets.update({str(i): _ticket(i) for i in range(1, 51)}))
    db = SQLiteBackend(isolated_storage)
    before = db.inspect()

    def edit(data):
        data.authorized_users["1"]["nickname"] = "new"
        data.service_requests["2"]["review_messages"]["42"] = [{"chat_id": 42, "message_id": 123}]
        return data

    with monkeypatch.context() as patch:
        encode = Mock(wraps=sqlite_records._encode)
        patch.setattr(sqlite_records, "_encode", encode)
        patch.setattr(sqlite_backend, "read_store", lambda *_: pytest.fail("unexpected full store read"))
        returned = await storage.update_user_data(edit)
        assert encode.call_count == 2
        item = {"text": "third"}
        await storage.update_important_data(lambda d: d.tickets["1"]["messages"].append(item))
        assert encode.call_count == 3
        item["text"] = "tampered"
        returned.authorized_users["1"]["nickname"] = "leak"
        returned.service_requests["2"]["review_messages"].clear()
        assert storage.get_user_meta_copy(1)["nickname"] == "new"
        assert storage.get_ticket_copy(1)["messages"][-1]["text"] == "third"
        assert storage.review_message_targets(42, 42, 123) == {("service", "2")}

    after = db.inspect()
    assert after.revision == before.revision + 2
    assert {name for name, store in after.stores.items() if store.revision != before.stores[name].revision} == {
        "users.profiles",
        "subscriptions.requests",
        "support.ticket_messages",
    }
    assert after.data("support.ticket_messages")["2"] == before.data("support.ticket_messages")["2"]
    expected = storage.get_ticket_copy(1)
    storage.initialize_storage(isolated_storage)
    assert storage.get_ticket_copy(1) == expected
    assert storage.review_message_targets(42, 42, 123) == {("service", "2")}


async def test_audit_rolls_over_without_rewriting_history(isolated_storage, monkeypatch):
    def audit(data, n):
        storage.append_audit_entry(data, action=f"change-{n}", target_user_id=42, actor_meta=None)

    def fill(data):
        for i in range(2000):
            audit(data, i)

    await storage.update_user_data(fill)
    with monkeypatch.context() as patch:
        encode = Mock(wraps=sqlite_records._encode)
        patch.setattr(sqlite_records, "_encode", encode)
        await storage.update_user_data(lambda d: audit(d, 2000))
        assert encode.call_count == 1

    with closing(SQLiteBackend(isolated_storage).connect(read_only=True)) as db:
        assert db.execute("SELECT min(position),max(position),count(*) FROM audit_events").fetchone() == (1, 2000, 2000)
    storage.initialize_storage(isolated_storage)
    assert [row["action"] for row in storage.get_user_audit_entries(42, limit=2)] == ["change-2000", "change-1999"]
    await storage.update_user_data(lambda data: data.audit_log[-1]["details"].update(source="edited"))
    storage.initialize_storage(isolated_storage)
    assert storage.get_user_audit_entries(42)[0]["details"] == {"source": "edited"}


async def test_failed_runtime_patch_leaves_aggregate_and_indexes_untouched(isolated_storage, monkeypatch):
    await storage.update_user_data(lambda data: data.authorized_users.update({"42": _user(42)}))
    backend = SQLiteBackend(isolated_storage)
    before = backend.inspect()

    def change(data):
        data.authorized_users["42"]["nickname"] = "invalid"
        data.service_requests["3"] = _request(3, status="awaiting_link")
        storage.append_audit_entry(data, action="failed", actor_meta=None)

    def fail(self, step):
        if step == "after_store:subscriptions.requests":
            raise OSError("injected failure")

    with monkeypatch.context() as patch:
        patch.setattr(SQLiteBackend, "_checkpoint", fail)
        with pytest.raises(OSError, match="injected"):
            await storage.update_user_data(change)
    assert backend.inspect() == before
    assert storage.get_user_meta_copy(42)["nickname"] is None
    assert not storage.lifecycle_candidates()[2]
    with pytest.raises(SchemaError):
        await storage.update_user_data(lambda d: d.authorized_users["42"].update(unowned_field=1))
    with pytest.raises(SchemaError):
        await storage.update_user_data(
            lambda d: d.authorized_users.update(
                {"1": _admin(1, admin_level="owner"), "2": _admin(2, admin_level="owner")}
            )
        )
    assert backend.inspect() == before


async def test_receipt_cache_and_origin_collision(isolated_storage, monkeypatch):
    event = storage.make_outbox_event(kind="notice", recipient_ids=[42, 43], payload=message_payload("test"))
    key = event["id"]
    await storage.update_user_data(lambda d: storage.enqueue_user_outbox(d, event))
    with pytest.raises(StorageConflictError):
        await storage.update_important_data(lambda d: storage.enqueue_important_outbox(d, event))
    for uid in (42, 43):
        expected = storage.get_outbox_delivery("user", key, uid)
        assert await storage.update_outbox_recipient(
            "user", key, uid, expected, recipient_state(expected[1], status="delivered", attempts=1)
        )
        with monkeypatch.context() as patch:
            patch.setattr(sqlite_backend, "read_store", lambda *_: pytest.fail("unexpected receipt reload"))
            await storage.update_important_data(lambda d, uid=uid: d.zabbix_alerts.update(endpoint=str(uid)))
        storage.initialize_storage(isolated_storage)
        if uid == 42:
            assert storage.get_outbox_delivery("user", key, 42)[1]["status"] == "delivered"
    assert not storage.outbox_snapshot()


async def test_legacy_index_upgrade_preserves_sparse_histories_and_low_counters(isolated_storage):
    backend = SQLiteBackend(isolated_storage)
    with backend.unit_of_work() as uow:
        uow.tickets.replace_all(next_id=1, items={"7": {"id": 7, "user_id": 42}})
        uow.ticket_messages.put("7", _ticket(7)["messages"])
        uow.service_requests.replace_all(next_id=1, items={"2": _request(2), "6": _request(6)})
        uow.commit()
    with closing(backend.connect()) as db:
        db.execute("UPDATE ticket_messages SET position=4 WHERE position=1")
        db.execute("DROP INDEX outbox_incomplete_event_idx")
    before = backend.inspect()
    storage.initialize_storage(isolated_storage)
    assert not list(isolated_storage.glob("sqlite-backups/outbox-*.sqlite3"))
    for _ in range(2):
        storage.initialize_storage(isolated_storage, captcha_enabled=False)
    [backup] = isolated_storage.glob("sqlite-backups/outbox-*.sqlite3")
    assert SQLiteBackend(isolated_storage, database_path=backup).inspect() == backend.inspect() == before
    with closing(backend.connect(read_only=True)) as db:
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='outbox_incomplete_event_idx'").fetchone()
    await storage.update_important_data(lambda d: d.tickets["7"]["messages"].append({"text": "third"}))
    result = await storage.update_user_data(lambda d: create_request(d, user_id=42, status="pending", kind="trial"))
    assert result["id"] == 7
    storage.initialize_storage(isolated_storage)
    assert [v["text"] for v in storage.get_ticket_copy(7)["messages"]] == ["first", "second", "third"]
    assert storage.get_service_request_copy(2) == _request(2)
    assert backend.inspect().data("support.tickets")["next_id"] == 7


async def test_cached_pages_reorder_and_recheck_after_edits(isolated_storage):
    def users(data):
        data.authorized_users = {"1": _admin(1), "42": _user(42, nickname="Z"), "43": _user(43, nickname="A")}
        data.service_requests = {"1": _request(1), "2": _request(2), "3": _request(3, kind=state.REMNAWAVE_SETUP)}

    await storage.update_user_data(users)

    def ids():
        return [
            b.callback_data
            for row in users_list_kb().inline_keyboard
            for b in row
            if b.callback_data.startswith("users:user:")
        ]

    def page():
        return storage.request_page(state.ACTIVE_REQUEST_STATUSES, state.REMNAWAVE_SETUP, 5, 1)

    assert ids() == ["users:user:1", "users:user:43", "users:user:42"]
    assert (page().page, page().total, page().items[0]["id"]) == (1, 2, 1)

    def change(data):
        data.authorized_users["43"]["access_state"] = "blocked"
        data.service_requests["1"]["status"] = "approved"

    await storage.update_user_data(change)
    assert ids() == ["users:user:1", "users:user:42"]
    assert (page().page, page().total, page().items[0]["id"]) == (0, 1, 2)
    await storage.update_important_data(
        lambda d: d.tickets.update({"1": _ticket(1, assignee_id=1), "2": _ticket(2, assignee_id=2), "3": _ticket(3)})
    )
    for uid, ordered in [(1, [3, 1, 2]), (2, [3, 2, 1])]:
        view, counts = storage.ticket_page(uid, 0, 10)
        assert [x["id"] for x in view.items] == ordered
        assert counts == {"unpicked": 1, "mine": 1, "others": 1}
    await storage.update_important_data(lambda d: d.tickets["2"].update(status="closed"))
    assert storage.ticket_page(None, 0, 10)[0].items[0]["id"] == 2
    assert storage.assigned_tickets() == {"1": 1}
    assert storage.ticket_page(1, 0, 10)[0].total == 2


async def test_lifecycle_skips_idle_and_honors_deadlines(isolated_storage, monkeypatch):
    now = datetime(2026, 1, 1, 12, tzinfo=TZ)
    monkeypatch.setattr(state, "now", lambda: now)

    def prepare(data):
        data.authorized_users["1"] = _user(
            1, is_paid=True, service_tier="subscriber", subscription_end_at=(now + timedelta(days=4)).isoformat()
        )
        data.product_settings["current_period_end"] = (now + timedelta(days=31)).isoformat()

    await storage.update_user_data(prepare)
    with monkeypatch.context() as patch:
        patch.setattr(SQLiteBackend, "connect", lambda *_: pytest.fail("idle transaction"))
        await lifecycle.subscription_lifecycle_job(None)

    def due(data):
        data.authorized_users["2"] = _user(2, connection_url="https://connect.test/trial", trial_end_at=now.isoformat())
        data.service_requests["3"] = _request(3, status="awaiting_link", claimed_by_id=55, claimed_at=now.isoformat())

    await storage.update_user_data(due)
    storage.initialize_storage(isolated_storage)
    now += timedelta(days=1)
    await lifecycle.subscription_lifecycle_job(None)
    await lifecycle.subscription_lifecycle_job(None)
    assert storage.get_service_request_copy(3)["status"] == "pending"
    assert not storage.get_user_meta_copy(2)["connection_url"]
    assert sorted(e["kind"] for _, e in storage.outbox_snapshot()) == ["subscription_reminder_3d", "trial_expired"]


async def test_error_after_durable_commit_publishes_once(isolated_storage, monkeypatch):
    def fail(self, step):
        if step == "after_commit":
            raise OSError("after commit")

    with monkeypatch.context() as patch:
        patch.setattr(SQLiteBackend, "_checkpoint", fail)
        with pytest.raises(CommittedTransactionError):
            await storage.update_important_data(lambda d: d.tickets.update({"1": _ticket(1, assignee_id=5)}))
    assert storage.assigned_tickets() == {"1": 5}
    assert storage.get_ticket_copy(1)["assignee_id"] == 5
    assert SQLiteBackend(isolated_storage).inspect().revision == 2
    await storage.update_important_data(lambda d: d.tickets.clear())
    storage.initialize_storage(isolated_storage)
    assert storage.get_ticket_copy(1) is None
    assert not storage.assigned_tickets()
    assert not SQLiteBackend(isolated_storage).inspect().data("support.ticket_messages")
