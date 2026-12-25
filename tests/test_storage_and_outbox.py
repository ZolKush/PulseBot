"""Durable startup, atomic updates, recovery and delivery."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from telegram.error import TimedOut
from telegram.ext import ExtBot

from app import storage
from app.bot.persistence_sqlite import SQLitePersistence
from app.messaging import outbox
from app.messaging.payloads import message_payload
from app.persistence import SQLiteBackend, StorageConflictError
from app.persistence.io import encode_json, sha256_bytes
from app.persistence.layout import LAYOUT_FILE, STORE_SPECS, default_store_data
from app.persistence.migrate_sqlite import migrate_to_sqlite
from app.persistence.startup import prepare_storage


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


@pytest.mark.asyncio
async def test_upgrade_preserves_source_and_does_not_repeat_on_restart(tmp_path):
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
    storage.initialize_storage(tmp_path)
    assert storage.get_user_meta_copy(42)["nickname"] == "Before"
    await storage.update_user_data(lambda data: data.authorized_users["42"].update(nickname="After"))
    assert prepare_storage(tmp_path)["action"] == "existing"
    restarted = backend.inspect()
    assert restarted.data("users.profiles")["42"]["nickname"] == "After"
    for name in stores:
        if name.startswith("monitoring."):
            assert restarted.stores[name] == initial.stores[name]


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
    await asyncio.gather(
        first.update_user_data(42, {"request": 7}),
        first.update_conversation("product_flow", (42, 42), 1),
    )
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
