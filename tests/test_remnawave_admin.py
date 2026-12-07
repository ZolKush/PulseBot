from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from telegram.ext import CallbackQueryHandler, CommandHandler

from app import storage
from app.administration.views import administration_markup
from app.bot.application import build_application
from app.config import SETTINGS
from app.config.schema import AppSettings
from app.remnawave.access import OwnerRequired
from app.remnawave.administration import Administration, OwnerAction
from app.remnawave.handlers import remnawave_callback, remnawave_command
from app.remnawave.runtime import configured_integration
from tests.product_support import _callback_update
from tests.remnawave_support import MockPanel, configure, context, future, panel_user, runtime, seed


def _buttons(meta) -> list[str]:
    return [button.callback_data for row in administration_markup(meta).inline_keyboard for button in row]


@pytest.mark.asyncio
@pytest.mark.parametrize("uid", [2, 42, 43, 44, 99])
async def test_admin_api_and_direct_forged_callbacks_have_owner_checks(isolated_storage, monkeypatch, uid):
    configure(monkeypatch, enabled=False)
    await seed()
    await storage.upsert_user_meta(43, {"user_id": 43, "role": "admin", "staff_title": "lead"})
    await storage.upsert_user_meta(44, {"user_id": 44, "role": "admin", "access_state": "logged_out"})
    panel = MockPanel(panel_user())
    bot = runtime(panel, enabled=False)
    admin = Administration(bot)
    try:
        assert "rw:home" not in _buttons(storage.get_user_meta_copy(uid) or {})
        for action in ("home", "dry", "pause", "queue:0", "confirm:" + "1" * 24, "apply:" + "2" * 24, "retry:1"):
            update, ctx = _callback_update(uid, f"rw:{action}")
            await remnawave_callback(update, ctx, admin=admin)
            update.callback_query.edit_message_text.assert_not_awaited()
        update, _ = _callback_update(uid)
        await remnawave_command(update, SimpleNamespace(args=["bind", "42", "19"]), admin=admin)
        for call in (
            admin.metrics(uid),
            admin.probe(uid),
            admin.synchronize(uid),
            admin.pause(uid, False),
            admin.dry_run(uid),
            admin.read_page(uid, "journal", 0),
            admin.apply(uid, "fake"),
            admin.apply_action(uid, "fake"),
            admin.retry(uid, 1),
            bot.migration.bind(uid, 42, 19, None),
            bot.worker.accept_panel_state(uid, 1),
        ):
            with pytest.raises(OwnerRequired):
                await call
        with pytest.raises(OwnerRequired):
            admin.stage(uid, OwnerAction(uid, "create", 42, end=future()))
        with pytest.raises(OwnerRequired):
            admin.stage(uid, OwnerAction(uid, "name", 42, username="Ivan_Chernov"))
        assert panel.calls == []
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_owner_routes_and_jobs_are_registered_and_manage_pause(isolated_storage, monkeypatch):
    configure(monkeypatch)
    await seed()
    assert "rw:home" in _buttons(storage.get_user_meta_copy(1))
    panel = MockPanel()
    bot = runtime(panel)
    monkeypatch.setattr("app.bot.application.configured_integration", lambda: bot)
    app = build_application()
    assert any(isinstance(handler, CommandHandler) and "remnawave" in handler.commands for handler in app.handlers[0])
    handler = next(
        handler
        for handler in app.handlers[0]
        if isinstance(handler, CallbackQueryHandler) and handler.pattern.match("rw:home")
    )
    assert handler.block is False and handler.pattern.match("rw:apply:" + "a" * 24)
    assert {job.name for job in app.job_queue.jobs()} >= {"remnawave_sync", "remnawave_queue"}
    try:
        await bot.start()
        admin = Administration(bot)
        update, ctx = _callback_update(1, "rw:home")
        ctx.bot = AsyncMock()
        await handler.callback(update, ctx)
        assert "RemnaWave" in update.callback_query.edit_message_text.call_args.args[0]
        await admin.pause(1, True)
        await bot.queue_job(context())
        assert panel.calls == [] and (await bot.store.read_control())["paused"] == 1
        await admin.pause(1, False)
        await bot.queue_job(context())
        assert panel.calls and (await admin.metrics(1))["available"]
    finally:
        await bot.close()


def test_default_configuration_and_handlers_preserve_legacy_use():
    assert not SETTINGS.REMNAWAVE_ENABLED and configured_integration() is None
    app = build_application()
    assert not any(job.name.startswith("remnawave_") for job in app.job_queue.jobs())
    assert not any(
        isinstance(handler, CommandHandler) and "remnawave" in handler.commands for handler in app.handlers[0]
    )


@pytest.mark.parametrize(
    "values",
    [
        {"REMNAWAVE_ENABLED": True},
        {"REMNAWAVE_BASE_URL": "https://user:password@panel.example.test"},
        {"REMNAWAVE_BASE_URL": "https://panel.example.test/api"},
        {"REMNAWAVE_SYNC_INTERVAL": 15},
        {"REMNAWAVE_WEBHOOK_ENABLED": True},
        {"REMNAWAVE_TEMPLATE": {"traffic_limit_bytes": 1, "traffic_limit_strategy": "INVALID"}},
    ],
)
def test_invalid_config_fails_early_without_exposing_values(values):
    with pytest.raises(ValidationError) as error:
        AppSettings(ZABBIX_API_URL="https://monitor.example.test/api_jsonrpc.php", **values)
    assert "user:password" not in str(error.value)
