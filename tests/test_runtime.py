"""Offline startup, configuration, single-instance protection and shutdown."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import ssl
import subprocess
import sys
from datetime import timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError
from telegram.error import BadRequest, NetworkError, RetryAfter, TimedOut
from telegram.ext import CallbackQueryHandler, CommandHandler, ConversationHandler

from app.bot.application import build_application
from app.bot.error_notifications import ErrorReporter
from app.bot.job_queue import ManagedJobQueue
from app.config.schema import AppSettings
from app.config.secrets import load_required_secrets
from app.messaging import telegram_network as network
from app.monitoring.zabbix import ZabbixClient, ZabbixError, rpc
from app.runtime.lock import InstanceAlreadyRunning, SingleInstanceLock
from app.runtime.logging import JsonLogFormatter, SecretRedactingFormatter
from tests.product_support import _admin, _callback_update, seed_user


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


@pytest.mark.asyncio
async def test_telegram_retries_only_unsent_requests(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger="maint-bot")
    sleep = AsyncMock()
    monkeypatch.setattr(network, "asyncio", SimpleNamespace(sleep=sleep))
    ok = httpx.Response(200, json={"ok": True, "result": True})
    send = AsyncMock(side_effect=[httpx.ConnectError("private"), httpx.ConnectTimeout("private"), ok])
    url = "https://example.test/private/sendMessage"
    async with network.TelegramRequest(httpx_kwargs={"transport": httpx.MockTransport(send)}) as request:
        assert await request.post(url) is True
        assert [call.args[0] for call in sleep.await_args_list] == [0.3, 1.0]
        assert send.await_count == 3
        send.side_effect = httpx.ConnectError("private")
        with pytest.raises(NetworkError):
            await request.post(url)
        assert send.await_count == 6
        with network.managed_delivery(), pytest.raises(NetworkError):
            await request.post(url)
        assert send.await_count == 7
        with pytest.raises(NetworkError):
            await request.post(url, connect_timeout=0.01)
        assert send.await_count == 8
        sleep.side_effect = asyncio.CancelledError
        with pytest.raises(asyncio.CancelledError):
            await request.post(url)
        assert send.await_count == 9
    records = [r for r in caplog.records if r.name == "maint-bot"]
    assert records[0].reason == "connect" and records[0].operation == "sendMessage"
    assert records[2].action == "telegram_recovered" and records[2].attempts == 3
    for formatter in (SecretRedactingFormatter(), JsonLogFormatter()):
        assert all("private" not in formatter.format(record) for record in records)


@pytest.mark.asyncio
async def test_telegram_never_replays_uncertain_delivery_or_api_rejections():
    certificate = httpx.ConnectError("private")
    certificate.__cause__ = ssl.SSLCertVerificationError("private")
    for outcome, expected in (
        (certificate, NetworkError),
        (httpx.ReadTimeout("private"), TimedOut),
        (httpx.WriteError("private"), NetworkError),
        (httpx.RemoteProtocolError("private"), NetworkError),
        (httpx.Response(503, json={"ok": False}), NetworkError),
        (httpx.Response(400, json={"ok": False}), BadRequest),
        (httpx.Response(429, json={"parameters": {"retry_after": 20}}), RetryAfter),
    ):
        send = AsyncMock(side_effect=[outcome])
        async with network.TelegramRequest(httpx_kwargs={"transport": httpx.MockTransport(send)}) as request:
            with pytest.raises(expected):
                await request.post("https://example.test/sendMessage")
        send.assert_awaited_once()


@pytest.mark.asyncio
async def test_exhausted_telegram_connect_has_safe_details(isolated_storage, monkeypatch, caplog):
    await seed_user(_admin(1))
    app = build_application()
    update, _ = _callback_update(42, "menu:help")
    monkeypatch.setattr(network, "_RETRY_DELAYS", (0, 0))
    failure = httpx.ConnectError("private")
    failure.__cause__ = ssl.SSLError("private")
    requests = AsyncMock(side_effect=failure)
    monkeypatch.setattr(httpx.AsyncClient, "request", requests)
    with pytest.raises(NetworkError) as error:
        await app.bot.send_message(chat_id=42, text="private")
    await app.process_error(update, error.value)
    assert requests.await_count == 3
    terminal = next(r for r in caplog.records if getattr(r, "action", "") == "menu_help")
    assert terminal.attempts == 3 and terminal.reason == "tls" and terminal.operation == "sendMessage"
    assert terminal.duration_ms >= 0 and terminal.error_id.startswith("ERR-")
    assert "private" not in repr(terminal.__dict__) and not getattr(terminal, "trace", None)


@pytest.mark.asyncio
async def test_polling_outage_is_log_only_until_valid_empty_poll(isolated_storage, monkeypatch, caplog):
    await seed_user(_admin(1))
    app = build_application()
    send = AsyncMock()
    monkeypatch.setattr(type(app.bot), "send_message", send)
    caplog.set_level(logging.INFO, logger="maint-bot")
    clock = SimpleNamespace(monotonic=lambda: clock.now)
    monkeypatch.setattr(network, "time", clock)
    ok = httpx.Response(200, json={"ok": True, "result": []})
    requests = AsyncMock(
        side_effect=[
            httpx.Response(503, json={"description": "private"}),
            httpx.ReadTimeout("private"),
            httpx.Response(502, text="private"),
            ok,
            ok,
        ]
    )
    monkeypatch.setattr(httpx.AsyncClient, "request", requests)
    for clock.now in (1, 21, 61):
        with pytest.raises(NetworkError) as failure:
            await app.bot.get_updates(timeout=10)
        if not isinstance(failure.value, TimedOut):
            await app.process_error(None, failure.value)
    clock.now = 65
    assert await app.bot.get_updates(timeout=10) == ()
    assert await app.bot.get_updates(timeout=10) == ()
    assert requests.await_count == 5
    send.assert_not_awaited()
    records = [r for r in caplog.records if r.name == "maint-bot"]
    assert [r.action for r in records] == ["polling", "polling", "polling_restored"]
    assert records[0].http_status == 503 and records[1].http_status == 502
    assert records[-1].failed == 3 and records[-1].duration_ms == 64000
    assert "private" not in caplog.text
    assert all(not getattr(r, "trace", None) and "private" not in repr(r.__dict__) for r in records)


@pytest.mark.asyncio
async def test_zabbix_certificate_and_invalid_responses_are_not_retried(monkeypatch):
    monkeypatch.setattr(rpc, "_RETRY_DELAY", 0)
    certificate = httpx.ConnectError("private")
    certificate.__cause__ = ssl.SSLCertVerificationError("private")
    for failure in (
        certificate,
        httpx.Response(200, text="private"),
        httpx.Response(503, headers={"Retry-After": "9"}),
    ):
        post = AsyncMock(side_effect=[failure])
        async with ZabbixClient("https://example.test/", "private", transport=httpx.MockTransport(post)) as client:
            with pytest.raises(ZabbixError) as error:
                await client.hosts()
        post.assert_awaited_once()
        assert "private" not in str(error.value)


@pytest.mark.asyncio
async def test_network_failures_never_consume_cards_or_summaries(isolated_storage, monkeypatch, caplog):
    await seed_user(_admin(1))
    reporter = ErrorReporter()
    now = 0
    monkeypatch.setattr("app.bot.error_notifications.time", SimpleNamespace(monotonic=lambda: now))
    update, context = _callback_update(42, "menu:help")
    for error in (NetworkError("private"), TimedOut()):
        context.error = error
        for _ in range(3):
            await reporter.on_error(update, context)
        context.job = SimpleNamespace(name="outbox_delivery")
        await reporter.on_error(None, context)
        context.job = None
    assert "private" not in caplog.text
    context.bot.send_message.assert_not_awaited()
    for error in (BadRequest("private"), RuntimeError(), KeyError(), TypeError(), ValueError()):
        context.error = error
        await reporter.on_error(update, context)
    assert context.bot.send_message.await_count == 5
    now = 100000
    await reporter.flush(context)
    assert context.bot.send_message.await_count == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ReadTimeout, 502, 503, 504, 403, 429, 200])
async def test_zabbix_retries_read_only_transient_failures(failure, monkeypatch, caplog):
    monkeypatch.setattr(rpc, "_RETRY_DELAY", 0)
    caplog.set_level(logging.INFO, logger="maint-bot")
    first = (
        httpx.Response(failure, json={"jsonrpc": "2.0", "id": 1, "error": {"message": "private"}})
        if isinstance(failure, int)
        else failure("private")
    )
    ok = httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": [{"hostid": "42", "name": "private"}]})
    post = AsyncMock(side_effect=[first, ok])
    async with ZabbixClient("https://example.test/", "private", transport=httpx.MockTransport(post)) as client:
        if failure in (403, 429, 200):
            with pytest.raises(ZabbixError):
                await client.hosts()
            post.assert_awaited_once()
        else:
            assert (await client.hosts())[0].id == "42"
            assert post.await_count == 2 and "succeeded after retry" in caplog.text
    assert "private" not in caplog.text
