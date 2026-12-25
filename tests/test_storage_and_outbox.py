"""Durable startup, atomic updates, recovery and delivery."""

from __future__ import annotations

import asyncio
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import TimedOut
from telegram.ext import ExtBot

from app import storage
from app.bot.persistence_sqlite import SQLitePersistence
from app.messaging import outbox, review_sync
from app.messaging.payloads import message_payload
from app.persistence import SQLiteBackend, StorageConflictError, sqlite_backend
from app.persistence.errors import MigrationError
from app.persistence.io import encode_json, sha256_bytes
from app.persistence.layout import LAYOUT_FILE, STORE_SPECS, default_store_data
from app.persistence.migrate_sqlite import migrate_to_sqlite
from app.persistence.startup import prepare_storage
from tests.product_support import _admin, _user, seed_user


def test_fresh_container_storage_is_initialized_once(tmp_path: Path) -> None:
    (tmp_path / "conf").mkdir()
    (tmp_path / "conf/bot.json").write_text("{}", encoding="utf-8")

    first = prepare_storage(tmp_path)
    second = prepare_storage(tmp_path)

    assert first["action"] == "initialized"
    assert second["action"] == "existing"
    assert first["revision"] == second["revision"] == 1
    assert SQLiteBackend(tmp_path).inspect().data("users.profiles") == {}
    assert not (tmp_path / "sqlite-backups").exists()


def _legacy_source(root):
    stores = default_store_data()
    stores["users.profiles"]["42"] = {"user_id": 42, "nickname": "Before"}
    stores["access.grants"]["42"] = {"role": "user", "access_state": "approved"}
    stores["subscriptions.accounts"]["42"] = {"service_tier": "basic"}
    entries = {}
    for name, data in stores.items():
        if name.startswith("monitoring."):
            data["legacy"] = {"status": "up"}
        relative = STORE_SPECS[name].relative_path
        revision = 2 if name == "users.profiles" else 1
        raw = encode_json({"schema_version": 1, "store": name, "revision": revision, "data": data})
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        entries[name] = {"schema_version": 1, "path": relative, "revision": revision, "sha256": sha256_bytes(raw)}
    (root / LAYOUT_FILE).write_bytes(
        encode_json(
            {
                "schema_version": 1,
                "layout": "split-json",
                "revision": 2,
                "transaction_id": "fixture",
                "migration": None,
                "stores": entries,
            }
        )
    )
    return stores


def test_upgrade_preserves_source_and_does_not_repeat_on_restart(tmp_path):
    stores = _legacy_source(tmp_path)
    paths = {p: p.read_bytes() if p.is_file() else None for p in tmp_path.rglob("*")}
    assert migrate_to_sqlite(tmp_path, dry_run=True).dry_run
    assert paths == {p: p.read_bytes() if p.is_file() else None for p in tmp_path.rglob("*")}
    path = tmp_path / "users/profiles.json"
    original = path.read_bytes()
    result = prepare_storage(tmp_path)
    assert result["action"] == "migrated"
    assert path.read_bytes() == original
    assert (Path(result["backup_path"]) / "users/profiles.json").read_bytes() == original
    backend = SQLiteBackend(tmp_path)
    initial = backend.inspect()
    assert {name: initial.data(name) for name in stores} == stores
    with backend.unit_of_work() as uow:
        assert uow.profiles.get(42)["nickname"] == "Before"
        uow.profiles.put(42, {"user_id": 42, "nickname": "After"})
        uow.commit()
    assert prepare_storage(tmp_path)["action"] == "existing"
    assert backend.inspect().data("users.profiles")["42"]["nickname"] == "After"


def test_incomplete_storage_is_never_replaced(tmp_path):
    source = tmp_path / "users/profiles.json"
    source.parent.mkdir()
    source.write_bytes(b"partial")
    with pytest.raises(StorageConflictError):
        prepare_storage(tmp_path)
    assert source.read_bytes() == b"partial"
    assert not SQLiteBackend(tmp_path).exists()


def test_failure_mid_transaction_rolls_back_all_tables(tmp_path: Path) -> None:
    backend = SQLiteBackend(tmp_path)
    before = backend.bootstrap()

    def fail(name: str) -> None:
        if name == "after_store:messaging.outbox":
            raise OSError("injected failure")

    failing = SQLiteBackend(tmp_path, failpoint=fail)
    with pytest.raises(OSError, match="injected"):
        failing.commit(
            base_revision=1,
            changes={
                "users.profiles": {"42": {"user_id": 42}},
                "messaging.outbox": {"event": {"id": "event", "recipients": {"42": {"status": "pending"}}}},
            },
        )
    assert backend.snapshot() == before


@pytest.mark.asyncio
async def test_concurrent_user_updates_are_not_lost(isolated_storage: Path) -> None:
    def increment(cfg: storage.UserData) -> None:
        current = dict(cfg.authorized_users.get("42") or {"user_id": 42, "access_state": "approved"})
        current["nickname"] = str(int(current.get("nickname") or 0) + 1)
        cfg.authorized_users["42"] = storage.UserData._normalize_user(current)

    await asyncio.gather(*(storage.update_user_data(increment) for _ in range(25)))

    assert storage.get_user_meta_copy(42)["nickname"] == "25"
    on_disk = SQLiteBackend(isolated_storage).inspect()
    assert on_disk.data("users.profiles")["42"]["nickname"] == "25"


@pytest.mark.asyncio
async def test_telegram_dialog_survives_restart(tmp_path):
    prepare_storage(tmp_path)
    database = SQLiteBackend(tmp_path).database_path
    first = SQLitePersistence(database)
    first.set_bot(ExtBot("123:LOCAL_ONLY"))
    await first.update_user_data(42, {"request": 7})
    await first.update_conversation("product_flow", (42, 42), 1)
    await first.flush()
    restarted = SQLitePersistence(database)
    restarted.set_bot(ExtBot("123:LOCAL_ONLY"))
    assert (await restarted.get_user_data())[42] == {"request": 7}
    assert await restarted.get_conversations("product_flow") == {(42, 42): 1}


@pytest.mark.asyncio
async def test_outbox_retries_only_unsent_messages_after_restart(isolated_storage):
    event = storage.make_outbox_event(kind="notice", recipient_ids=[42, 43], payload=message_payload("notice"))
    await storage.update_user_data(lambda data: storage.enqueue_user_outbox(data, event))
    bot = AsyncMock()
    bot.send_message.side_effect = [None, TimedOut()]
    await outbox.process_outbox(bot)
    storage.initialize_storage(isolated_storage)
    pending = storage.outbox_snapshot()[0][1]["recipients"]
    assert pending["42"]["status"] == "delivered"
    assert pending["43"]["status"] == "pending"

    def retry_now(data):
        data.outbox[event["id"]]["recipients"]["43"]["next_attempt_at"] = None

    await storage.update_user_data(retry_now)
    bot.send_message.side_effect = None
    await outbox.process_outbox(bot)
    assert [call.kwargs["chat_id"] for call in bot.send_message.await_args_list] == [42, 43, 43]
    assert storage.outbox_snapshot() == []


@pytest.mark.asyncio
async def test_runtime_reuses_unchanged_stores_and_refreshes_external_changes(tmp_path, monkeypatch):
    legacy = _legacy_source(tmp_path)
    prepare_storage(tmp_path)
    storage.initialize_storage(tmp_path)
    db = SQLiteBackend(tmp_path)
    before = db.inspect()
    # Warm the runtime cache without making a write or publishing a mutable reference.
    copy = await storage.update_user_data(lambda data: data.authorized_users["42"])
    copy["nickname"] = "leaked"
    assert storage.get_user_meta_copy(42)["nickname"] == "Before"
    assert db.inspect() == before

    reads = []
    read = sqlite_backend.read_store

    def track(connection, name, next_id):
        reads.append(name)
        return read(connection, name, next_id)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite_backend, "read_store", track)
        await storage.update_user_data(lambda data: data.authorized_users["42"].update(nickname="Edited"))
    assert set(reads) <= {"users.profiles"}
    after = db.inspect()
    assert after.revision == before.revision + 1
    assert {k for k in after.stores if after.stores[k].revision != before.stores[k].revision} == {"users.profiles"}
    for name in legacy:
        if name.startswith("monitoring."):
            assert after.stores[name] == before.stores[name]
    with db.unit_of_work() as uow:
        uow.profiles.put(42, {"user_id": 42, "nickname": "External"})
        uow.commit()
    assert await storage.update_important_data(lambda _: storage.get_user_meta_copy(42)["nickname"]) == "External"
    storage.initialize_storage(tmp_path)
    assert storage.get_user_meta_copy(42)["nickname"] == "External"


@pytest.mark.asyncio
async def test_cancelled_commit_finishes_before_unlock_and_publishes(isolated_storage, monkeypatch):
    entered, finish = threading.Event(), threading.Event()
    commit = SQLiteBackend.commit

    def delayed_commit(self, **kwargs):
        entered.set()
        if not finish.wait(5):
            raise TimeoutError("test commit blocked")
        return commit(self, **kwargs)

    monkeypatch.setattr(SQLiteBackend, "commit", delayed_commit)
    writer = asyncio.create_task(seed_user(_user(42)))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        writer.cancel()
        await asyncio.sleep(0)
        writer.cancel()
        await asyncio.sleep(0)
        assert not writer.done()
        assert storage.get_user_meta_copy(42) is None
    finally:
        finish.set()
    with pytest.raises(asyncio.CancelledError):
        await writer
    assert storage.get_user_meta_copy(42)["user_id"] == 42
    assert SQLiteBackend(isolated_storage).inspect().data("users.profiles")["42"]["user_id"] == 42
    await seed_user(_user(43))
    assert set(storage.authorized_users_snapshot()) == {"42", "43"}


@pytest.mark.asyncio
async def test_outbox_limits_due_work_and_respects_changes_during_send(isolated_storage, monkeypatch):
    event = storage.make_outbox_event(kind="notice", recipient_ids=[1, 2, 3, 4, 5], payload=message_payload("test"))
    key = event["id"]
    event["recipients"]["1"]["next_attempt_at"] = "2099-12-01T10:00:00+03:00"
    event["recipients"]["2"]["status"] = "dead_letter"
    await storage.update_user_data(lambda data: storage.enqueue_user_outbox(data, event))
    assert await storage.due_outbox(2) == [("user", key, 3), ("user", key, 4)]
    bot = AsyncMock()

    async def concurrent_change(**kwargs):
        def modify(data):
            states = data.outbox[key]["recipients"]
            states["3"]["status"] = "terminal"
            del states["4"]

        await storage.update_user_data(modify)

    bot.send_message.side_effect = concurrent_change
    monkeypatch.setattr(outbox, "MAX_DELIVERIES_PER_RUN", 2)
    assert await outbox.process_outbox(bot) == 1
    assert bot.send_message.await_args.kwargs["chat_id"] == 3
    bot.send_message.side_effect = None
    db = SQLiteBackend(isolated_storage)
    before = db.inspect()
    assert await outbox.process_outbox(bot) == 1
    after = db.inspect()
    assert after.revision == before.revision + 1
    assert after.stores["messaging.outbox"].revision == before.stores["messaging.outbox"].revision + 1
    assert all(after.stores[k] == v for k, v in before.stores.items() if k != "messaging.outbox")
    storage.initialize_storage(isolated_storage)
    states = storage.outbox_snapshot()[0][1]["recipients"]
    assert {uid: rec["status"] for uid, rec in states.items()} == {
        "1": "pending",
        "2": "dead_letter",
        "3": "terminal",
        "5": "delivered",
    }
    assert await outbox.process_outbox(bot) == 0


@pytest.mark.asyncio
async def test_review_registration_retries_after_restart_without_resend(isolated_storage, monkeypatch):
    await seed_user(_admin(42))
    event = storage.make_outbox_event(
        kind="review", recipient_ids=[42], payload=message_payload("review"), completion={"type": "review_card"}
    )
    await storage.update_user_data(lambda data: storage.enqueue_user_outbox(data, event))
    register = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(review_sync, "record_review_delivery", register)
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=55, chat_id=42)
    assert await outbox.process_outbox(bot) == 1
    storage.initialize_storage(isolated_storage)
    _, state = storage.get_outbox_delivery("user", event["id"], 42)
    assert state["status"] == "delivered_pending_registration"
    assert state["delivered_message_id"] == 55
    await storage.update_user_data(lambda data: data.outbox[event["id"]]["recipients"]["42"].update(next_attempt_at=""))
    assert await outbox.process_outbox(bot) == 1
    assert register.await_count == 2
    assert register.await_args.args[-1].message_id == 55
    bot.send_message.assert_awaited_once()
    assert storage.outbox_snapshot() == []


def test_import_requires_regular_store_files(tmp_path, monkeypatch):
    _legacy_source(tmp_path)
    profile = tmp_path / "users/profiles.json"
    original = profile.rename(tmp_path / "original.json")
    profile.mkdir()
    with pytest.raises(MigrationError, match="regular file"):
        migrate_to_sqlite(tmp_path, dry_run=True)
    if hasattr(os, "mkfifo"):
        profile.rmdir()
        profile.symlink_to(original)
        with pytest.raises(MigrationError, match="symbolic links"):
            migrate_to_sqlite(tmp_path, dry_run=True)
        profile.unlink()
        os.mkfifo(profile)
        read = Path.read_bytes

        def guarded_read(path):
            assert not path.is_fifo(), "opening a FIFO here would block migration"
            return read(path)

        monkeypatch.setattr(Path, "read_bytes", guarded_read)
        with pytest.raises(MigrationError, match="regular file"):
            migrate_to_sqlite(tmp_path, dry_run=True)
    assert not SQLiteBackend(tmp_path).exists()
    assert not (tmp_path / "sqlite-backups").exists()


def test_source_checksum_and_interrupted_json_writes_block_upgrade(tmp_path):
    _legacy_source(tmp_path)
    pending = tmp_path / ".transactions" / "pending"
    pending.mkdir(parents=True)
    with pytest.raises(StorageConflictError, match="pending JSON"):
        migrate_to_sqlite(tmp_path, dry_run=True)
    pending.rmdir()
    profile = tmp_path / "users/profiles.json"
    profile.write_bytes(profile.read_bytes() + b" ")
    with pytest.raises(MigrationError, match="checksum"):
        migrate_to_sqlite(tmp_path, dry_run=True)
    assert not SQLiteBackend(tmp_path).exists()
    assert not (tmp_path / "sqlite-backups").exists()


@pytest.mark.asyncio
async def test_delivery_does_not_consume_a_replacement_with_the_same_id(isolated_storage):
    event = storage.make_outbox_event(kind="notice", recipient_ids=[42], payload=message_payload("old"))
    await storage.update_user_data(lambda data: storage.enqueue_user_outbox(data, event))
    bot = AsyncMock()

    async def replace(**kwargs):
        def modify(data):
            data.outbox[event["id"]]["payload"] = message_payload("new")

        await storage.update_user_data(modify)

    bot.send_message.side_effect = replace
    assert await outbox.process_outbox(bot) == 1
    storage.initialize_storage(isolated_storage)
    bot.send_message.side_effect = None
    assert await outbox.process_outbox(bot) == 1
    assert [call.kwargs["text"] for call in bot.send_message.await_args_list] == ["old", "new"]
    assert not storage.outbox_snapshot()


@pytest.mark.asyncio
async def test_legacy_recipients_without_status_and_obsolete_notices(tmp_path):
    db = SQLiteBackend(tmp_path)
    stores = default_store_data()
    for key, kind in (("old", "fail2ban_daily_digest"), ("live", "notice")):
        stores["messaging.outbox"][key] = {
            "id": key,
            "origin": "important",
            "kind": kind,
            "payload": message_payload(kind),
            "recipients": {"42": {}},
        }
    db.bootstrap(stores=stores)
    storage.initialize_storage(tmp_path)
    bot = AsyncMock()
    assert await outbox.process_outbox(bot) == 1
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.kwargs["text"] == "notice"
    assert not db.inspect().data("messaging.outbox")
