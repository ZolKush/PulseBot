from __future__ import annotations

import sqlite3
from contextlib import closing

import httpx
import pytest

from app import storage
from app.persistence.errors import SchemaError
from app.remnawave.administration import Administration
from app.remnawave.migration import BindingConflict
from app.remnawave.models import short_id_from_url
from app.subscriptions.requests.operations import create_request
from tests.remnawave_support import MockPanel, configure, panel_user, runtime, seed


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://sub.example.test/path/Aa-PT_1?source=app", "Aa-PT_1"),
        ("https://sub.example.test/api/sub/aB9d_Ef-G72hKLMn", "aB9d_Ef-G72hKLMn"),
        ("https://sub.example.test/api/sub/aB9d_Ef-G72hKLMn/singbox?source=app#client", "aB9d_Ef-G72hKLMn"),
        ("https://sub.example.test/api/sub/aB9d_Ef-G72hKLMn/v2ray-json/", "aB9d_Ef-G72hKLMn"),
        ("https://sub.example.test/api/sub/", None),
        ("https://sub.example.test/api/sub/aB9d_Ef-G72hKLMn/info", None),
        ("https://sub.example.test/api/sub/aB9d_Ef-G72hKLMn/happ", None),
        (
            "https://sub.example.test/prefix/46b1aebb-9a9f-4504-b78a-85da471de915",
            "46b1aebb-9a9f-4504-b78a-85da471de915",
        ),
        ("https://sub.example.test/A%62/", "Ab"),
        ("https://sub.example.test/A%2562/", None),
        ("https://user:password@sub.example.test/Ab", None),
        ("https://sub.example.test/foo%2FAb", None),
        ("https://sub.example.test/?shortUuid=Ab", None),
        ("https://sub.example.test/#Ab", None),
        ("https://sub.example.test\\another.example.test/Ab", None),
        ("vless://secure-id", None),
    ],
)
def test_short_id_from_subscription_link(url, expected):
    assert short_id_from_url(url) == expected


@pytest.mark.asyncio
async def test_dry_run_apply_and_repeat_use_short_uuid_and_preserve_local_history(isolated_storage, monkeypatch):
    configure(monkeypatch, enabled=False)
    original = "https://alias.example.test/sub/PrivateShortToken"
    await seed(connection_url=original, nickname="Иван", username="telegram_old", first_name="Иван")
    await storage.update_user_data(
        lambda cfg: create_request(cfg, kind="purchase", user_id=42, status="approved", comment="Старая оплата")
    )
    previous_requests = storage.service_requests_snapshot()
    before_revision = storage.storage_revision()
    panel = MockPanel(panel_user(telegram_id=None))
    bot = runtime(panel, enabled=False)
    admin = Administration(bot)
    try:
        await bot.start()
        preview = await admin.dry_run(1)
        assert [row.status for row in preview.rows] == ["link"]
        report = admin.report(1)
        assert "имя отличается" in report and "Telegram ID отсутствует" in report
        assert original not in report and "PrivateShortToken" not in report
        assert storage.storage_revision() == before_revision
        assert await bot.store.read_control() == {} and panel.writes == []
        assert not (storage.storage_data_dir() / "sqlite-backups").exists()
        assert (await admin.apply(1, preview.nonce))[42] == "связь подтверждена"
        assert panel.writes == [("PATCH", {"id": 19, "telegramId": 42})]

        assert len(list((storage.storage_data_dir() / "sqlite-backups").glob("remnawave-*.sqlite3"))) == 1
        [backup] = (storage.storage_data_dir() / "sqlite-backups").glob("remnawave-*.sqlite3")
        with closing(sqlite3.connect(backup)) as db:
            assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
            assert db.execute("SELECT COUNT(*) FROM subscription_requests").fetchone() == (1,)
        meta = storage.get_user_meta_copy(42)
        assert meta["remnawave_id"] == 19 and meta["subscription_name"] == "panel_user"
        assert meta["connection_url"] == original
        assert (meta["nickname"], meta["first_name"], meta["username"]) == ("Иван", "Иван", "telegram_old")
        assert storage.service_requests_snapshot() == previous_requests
        preview = await admin.dry_run(1)
        assert [row.status for row in preview.rows] == ["linked"]
        assert await admin.apply(1, preview.nonce) == {}
        assert len(panel.writes) == 1
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_conflicts_and_unmatched_users_are_reported_without_mutation(isolated_storage, monkeypatch):
    configure(monkeypatch, enabled=False)
    await seed(connection_url="https://sub.example.test/p/PrivateShortToken", nickname="panel_only")
    await storage.upsert_user_meta(43, {"user_id": 43, "connection_url": "https://sub.example.test/p/duplicate"})
    await storage.upsert_user_meta(44, {"user_id": 44, "connection_url": "https://another.example.test/duplicate"})
    await storage.upsert_user_meta(45, {"user_id": 45, "connection_url": "https://sub.example.test/localOnly"})
    panel = MockPanel(
        panel_user(telegram_id=1000),
        panel_user(20, None, name="another", short="duplicate"),
        panel_user(21, None, name="panel_only", short="panelOnly"),
    )
    bot = runtime(panel, enabled=False)
    try:
        preview = await bot.migration.dry_run(1)
        assert {row.uid: row.status for row in preview.rows} == {
            42: "telegram_conflict",
            43: "ambiguous",
            44: "ambiguous",
            45: "local_only",
        }
        assert preview.panel_duplicates["shortUuid"] == 1
        assert preview.panel_only == [(21, "panel_only")]
        assert await bot.migration.apply(1, preview, preview.nonce) == {}
        assert not panel.writes
        assert panel.users[19]["telegramId"] == 1000
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_migration_uses_case_sensitive_short_id_and_recognizes_known_format_suffix(isolated_storage, monkeypatch):
    configure(monkeypatch, enabled=False)
    original = "https://sub.example.test/api/sub/%50rivateShortToken/json?client=1"
    await seed(connection_url=original)
    await storage.upsert_user_meta(43, {"user_id": 43, "connection_url": "https://sub.example.test/privateshorttoken"})
    panel = MockPanel(panel_user(telegram_id=None))
    bot = runtime(panel, enabled=False)
    try:
        preview = await bot.migration.dry_run(1)
        assert [(row.uid, row.status) for row in preview.rows] == [(42, "link"), (43, "local_only")]
        await bot.migration.apply(1, preview, preview.nonce)
        assert storage.get_user_meta_copy(42)["connection_url"] == original
        assert storage.get_user_meta_copy(43).get("remnawave_id") is None
        assert panel.writes == [("PATCH", {"id": 19, "telegramId": 42})]
    finally:
        await bot.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["local", "panel"])
async def test_preview_changed_aborts_before_backup_or_writes(isolated_storage, monkeypatch, side):
    configure(monkeypatch, enabled=False)
    await seed(connection_url="https://sub.example.test/p/PrivateShortToken")
    panel = MockPanel(panel_user(telegram_id=None))
    bot = runtime(panel, enabled=False)
    try:
        preview = await bot.migration.dry_run(1)
        if side == "panel":
            panel.replace(19, trafficLimitBytes=76)
        else:
            await storage.mutate_user_meta(
                42, lambda meta: {**meta, "connection_url": "https://sub.example.test/changed"}
            )
        with pytest.raises(BindingConflict, match="preview_changed"):
            await bot.migration.apply(1, preview, preview.nonce)
        assert not panel.writes
        assert not (storage.storage_data_dir() / "sqlite-backups").exists()
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_partial_apply_can_resume_after_lost_remote_response(isolated_storage, monkeypatch):
    configure(monkeypatch, enabled=False)
    await seed(connection_url="https://sub.example.test/p/PrivateShortToken")
    await storage.upsert_user_meta(43, {"user_id": 43, "connection_url": "https://sub.example.test/p/SecondToken"})
    panel = MockPanel(panel_user(telegram_id=None), panel_user(20, None, name="second_user", short="SecondToken"))
    bot = runtime(panel, enabled=False)
    failed = False

    def lose_second_response(request):
        nonlocal failed
        if request.method == "PATCH" and b'"id":20' in request.content and not failed:
            failed = True
            panel.lose_response = True
        return None

    panel.before = lose_second_response
    try:
        preview = await bot.migration.dry_run(1)
        assert await bot.migration.apply(1, preview, preview.nonce) == {42: "связь подтверждена", 43: "api_connection"}
        assert panel.users[20]["telegramId"] == 43
        assert storage.get_user_meta_copy(43).get("remnawave_id") is None
        storage.initialize_storage(storage.storage_data_dir())
        preview = await bot.migration.dry_run(1)
        assert await bot.migration.apply(1, preview, preview.nonce) == {43: "связь подтверждена"}
        assert storage.get_user_meta_copy(43)["remnawave_id"] == 20
        assert len(panel.writes) == 2
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_manual_link_and_sqlite_unique_constraint(isolated_storage, monkeypatch):
    configure(monkeypatch, enabled=False)
    await seed()
    await storage.upsert_user_meta(43, {"user_id": 43})
    panel = MockPanel(panel_user(telegram_id=None))
    bot = runtime(panel, enabled=False)
    try:
        await bot.migration.bind(1, 42, 19, None)
        with pytest.raises(BindingConflict, match="binding_conflict"):
            await bot.migration.bind(1, 43, 19, None)
        with pytest.raises(sqlite3.IntegrityError):
            await storage.mutate_user_meta(43, lambda meta: {**meta, "remnawave_id": 19})
        assert storage.get_user_meta_copy(42)["remnawave_id"] == 19
        assert storage.get_user_meta_copy(43).get("remnawave_id") is None
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_schema_refuses_existing_duplicates_without_deleting_records(isolated_storage, monkeypatch):
    configure(monkeypatch, enabled=False)
    await seed(remnawave_id=19)
    await storage.upsert_user_meta(43, {"user_id": 43, "remnawave_id": 19})
    bot = runtime(MockPanel(), enabled=False)
    try:
        with pytest.raises(SchemaError, match="RemnaWave"):
            await bot.store.install()
        assert await bot.store.read_control() == {}
        assert all(storage.get_user_meta_copy(uid)["remnawave_id"] == 19 for uid in (42, 43))
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_http_and_permission_errors_never_suggest_a_missing_account(isolated_storage, monkeypatch):
    configure(monkeypatch, enabled=False)
    await seed()
    panel = MockPanel()
    panel.before = lambda request: httpx.Response(403)
    bot = runtime(panel, enabled=False)
    try:
        admin = Administration(bot)
        from app.remnawave.client import PanelError

        with pytest.raises(PanelError, match="authorization"):
            await admin.dry_run(1)
        assert "authorization" in admin.report(1)
    finally:
        await bot.close()
