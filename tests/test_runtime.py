"""Offline startup, configuration, single-instance protection and shutdown."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
from datetime import timedelta, timezone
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
        "pref:0:home",
        "pref:staff:0",
        "pref:23:except_24",
        "pref:23:off_errors",
        "inc:list:0",
        "inc:finish:" + "a" * 24,
        "inc:close:" + "1" * 24 + ":" + "a" * 16,
        "maint:indef:" + "a" * 32,
        "maint:replace:" + "b" * 32,
        "staff:profile",
        "users:cfg:42",
        "status:metrics:42:0",
        "product:req:view:1:archive:2",
    ):
        assert any(p.fullmatch(data) for p in patterns), data
    assert app.persistence is not None
    jobs = [job.name for job in app.job_queue.jobs()]
    assert len(set(jobs)) == len(jobs)
    assert {
        "maint_schedule_tick",
        "outbox_delivery",
        "subscription_lifecycle",
        "zabbix_problem_alerts",
        "error_summaries",
    } <= set(jobs)
    assert len(app.error_handlers) == 1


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


def test_service_logs_have_consistent_timestamp_context_and_safe_chained_trace():
    tz = timezone(timedelta(hours=3))
    secret = 'secret-"value'
    try:
        try:
            raise ValueError("private message")
        except ValueError as cause:
            raise RuntimeError("untrusted callback") from cause
    except RuntimeError as error:
        record = logging.LogRecord(
            "maint-bot",
            logging.ERROR,
            __file__,
            1,
            "Synchronization failed %s\nhttps://example.test/connection",
            (secret,),
            sys.exc_info(),
        )
        assert error.__cause__ is not None
    record.created = 0
    record.section = "RemnaWave"
    record.duration_ms = 354
    record.error_id = "ERR-00000001"
    record.result = {"nested": [secret, "Bearer private-key"], "callback_data": "private operation"}
    plain = SecretRedactingFormatter(tz=tz, secrets=[secret]).format(record)
    raw = JsonLogFormatter(tz=tz, secrets=[secret]).format(record)
    for line in (plain, raw):
        assert len(line.splitlines()) == 1
        assert all(word not in line for word in ("secret-", "private", "untrusted", "example.test"))
        assert all(word in line for word in ("ValueError", "RuntimeError", "ERR-00000001", "RemnaWave"))
    assert "duration_ms=354" in plain and "03:00:00.000+03:00" in plain
    payload = json.loads(raw)
    assert payload["ts"] == "1970-01-01T03:00:00.000+03:00"
    assert payload["duration_ms"] == 354
    record.name = "telegram.ext.Application"
    record.msg, record.args = "Processing update %s", ("private text",)
    assert "private" not in JsonLogFormatter().format(record)


def test_service_preflight_logs_and_manual_cli_are_separate(tmp_path):
    root = tmp_path / "db"
    conf = tmp_path / "conf"
    conf.mkdir(mode=0o700)
    settings = json.loads((Path(__file__).parents[1] / "examples/conf/docker-bot.json").read_text(encoding="utf-8"))
    settings.update(LOG_JSON=True, DATA_DIR=str(root), INSTANCE_LOCK_PATH=str(root / "runtime/instance.lock"))
    path = conf / "bot.json"
    path.write_text(json.dumps(settings), encoding="utf-8")
    path.chmod(0o600)
    env = dict(os.environ, MAINTBOT_CONFIG_DIR=str(conf), MAINTBOT_PTB_PICKLE="", PYTHONIOENCODING="utf-8")

    def run(*args):
        return subprocess.run(
            [sys.executable, "-B", "-m", *args], env=env, encoding="utf-8", capture_output=True, timeout=30
        )

    startup = ("app.persistence.startup", "--data-dir", str(root))
    for mode in ("initialized", "existing"):
        result = run(*startup, "--service-log")
        assert result.returncode == 0 and not result.stdout
        payload = json.loads(result.stderr)
        assert payload["mode"] == mode and payload["section"] == "Storage" and payload["stores"] > 0
        assert "data_dir" not in result.stderr
    assert json.loads(run(*startup).stdout)["action"] == "existing"
    check = run("app.config_check", "--service-log")
    assert check.returncode == 0 and json.loads(check.stderr)["action"] == "config_validated"
    assert "корректна" in run("app.config_check").stdout
    path.write_text('{"invalid": "private text"}', encoding="utf-8")
    invalid = run("app.config_check", "--service-log")
    assert invalid.returncode == 1 and "CRITICAL" in invalid.stderr and "private text" not in invalid.stderr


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
