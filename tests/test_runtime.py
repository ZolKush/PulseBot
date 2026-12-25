"""Offline startup, configuration, single-instance protection and shutdown."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import pytest
from pydantic import ValidationError
from telegram.ext import CallbackQueryHandler, CommandHandler, ConversationHandler

from app.bot.application import build_application
from app.bot.job_queue import ManagedJobQueue
from app.config.schema import AppSettings
from app.config.secrets import load_required_secrets
from app.runtime.lock import InstanceAlreadyRunning, SingleInstanceLock
from app.runtime.logging import JsonLogFormatter, SecretRedactingFormatter


def test_bot_builds_with_core_routes_and_jobs():
    app = build_application()
    handlers = app.handlers[0]
    commands = {name for handler in handlers if isinstance(handler, CommandHandler) for name in handler.commands}
    assert {"start", "help", "health", "subscription", "owner"} <= commands
    conversations = {
        handler.name for handler in handlers if isinstance(handler, ConversationHandler) and handler.persistent
    }
    assert {"product_flow", "ticket_flow", "maint_flow", "administration_flow"} <= conversations
    routes = list(handlers)
    for flow in handlers:
        if isinstance(flow, ConversationHandler):
            routes.extend(flow.entry_points)
            for state in flow.states.values():
                routes.extend(state)
    patterns = [h.pattern for h in routes if isinstance(h, CallbackQueryHandler) and hasattr(h.pattern, "fullmatch")]
    for data in (
        "staff:profile",
        "staff:mode:title",
        "staff:alias",
        "product:profile",
        "product:owner",
        "users:toggle:42",
        "users:cfg:42",
        "status:metrics:42:0",
        "product:req:view:1:archive:2",
    ):
        assert any(p.fullmatch(data) for p in patterns), data
    assert all(
        getattr(getattr(h, "callback", None), "__name__", "") != "ranepa_easter_egg"
        for group in app.handlers.values()
        for h in group
    )
    assert app.persistence is not None
    jobs = [job.name for job in app.job_queue.jobs()]
    assert len(set(jobs)) == len(jobs)
    assert {"maint_schedule_tick", "outbox_delivery", "subscription_lifecycle", "zabbix_problem_alerts"} <= set(jobs)


def test_required_configuration_rejects_missing_secrets_and_insecure_monitoring(tmp_path, monkeypatch):
    monkeypatch.delenv("ZABBIX_API_TOKEN")
    with pytest.raises(RuntimeError, match="ZABBIX_API_TOKEN"):
        load_required_secrets(tmp_path / "missing.env")
    with pytest.raises(ValidationError, match="ZABBIX_API_URL"):
        AppSettings(ZABBIX_API_URL="http://example.test/api_jsonrpc.php")


def test_logs_redact_secrets_in_messages_and_exceptions():
    secret = "synthetic-secret"
    for formatter in (SecretRedactingFormatter("%(message)s", secrets=[secret]), JsonLogFormatter(secrets=[secret])):
        error = RuntimeError(secret)
        record = logging.LogRecord(
            "test", logging.ERROR, __file__, 1, "token=%s", (secret,), (type(error), error, None)
        )
        rendered = formatter.format(record)
        assert secret not in rendered
        assert rendered.count("[REDACTED]") >= 2


def test_single_instance_lock_is_first_process_wins(tmp_path: Path) -> None:
    path = tmp_path / "maintbot.lock"
    first = SingleInstanceLock(path)
    second = SingleInstanceLock(path)
    first.acquire()
    try:
        with pytest.raises(InstanceAlreadyRunning):
            second.acquire()
    finally:
        first.release()

    second.acquire()
    second.release()


@pytest.mark.asyncio
async def test_shutdown_cancels_stuck_jobs_and_awaits_resource_cleanup():
    queue = ManagedJobQueue(drain_timeout=0.01)
    started = asyncio.Event()
    closed = asyncio.Event()

    async def callback(context):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.01)
            closed.set()

    task = asyncio.create_task(queue.managed(callback)(None))
    await asyncio.wait_for(started.wait(), timeout=1)
    await asyncio.wait_for(queue.stop(), timeout=1)
    assert task.cancelled()
    assert closed.is_set()
