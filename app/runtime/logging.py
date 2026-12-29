"""Single-line service logs with the same safe context in text and JSON."""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Iterable
from datetime import datetime, timezone, tzinfo
from typing import Any
from urllib.parse import quote, quote_plus

from .diagnostics import app_path, safe_trace, section_for

_REDACTED = "[REDACTED]"
_URL = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s<>]+")
_CREDENTIAL = re.compile(
    r"(?i)\b(?:bearer\s+|(?:[a-z0-9_]*(?:token|secret|password)|authorization|callback_data|initdata|body|text|payload)"
    r"""["']?\s*[:=]\s*).+"""
)
_TOKEN = re.compile(r"(?i)(?:bot)?\d{5,}:[a-z0-9_-]{20,}")
_PRIVATE_KEY = re.compile(
    r"(?i)(?:token|secret|password|authorization|callback_data|initdata|body|message|text|payload|url)$"
)
_FIELDS = (
    "error_id",
    "error_type",
    "reason",
    "http_status",
    "operation",
    "user_id",
    "chat_id",
    "action",
    "source",
    "job",
    "location",
    "function",
    "result",
    "mode",
    "revision",
    "stores",
    "total",
    "ok",
    "hosts",
    "problems",
    "changed",
    "linked",
    "unlinked",
    "chats",
    "candidates",
    "deleted",
    "expired",
    "failed",
    "processed",
    "cancelled",
    "attempts",
    "retry_sec",
    "duration_ms",
    "server_key",
    "cache_age_sec",
    "primary_port",
    "effective_port",
)
_EXTERNAL = {"telegram": "Telegram", "httpx": "HTTP", "httpcore": "HTTP", "apscheduler": "Scheduler", "asyncio": "Core"}


def _secret_values(values: Iterable[str] | None) -> tuple[str, ...]:
    variants: set[str] = set()
    for value in values or ():
        if value:
            variants.update(
                (value, quote(value, safe=""), quote_plus(value), json.dumps(value, ensure_ascii=False)[1:-1])
            )
    return tuple(sorted(variants, key=len, reverse=True))


class _ServiceFormatter(logging.Formatter):
    def __init__(
        self, fmt: str | None = None, *, secrets: Iterable[str] | None = None, tz: tzinfo = timezone.utc
    ) -> None:
        super().__init__(fmt)
        self._secrets = _secret_values(secrets)
        self._tz = tz
        self._custom_format = fmt is not None

    def _redact(self, value: str) -> str:
        for secret in self._secrets:
            value = value.replace(secret, _REDACTED)
        value = _URL.sub(_REDACTED, value)
        value = _TOKEN.sub(_REDACTED, value)
        value = _CREDENTIAL.sub(_REDACTED, value)
        return value.replace("\r", r"\r").replace("\n", r"\n")

    def _clean(self, value: Any) -> Any:
        if isinstance(value, dict):
            return {
                self._redact(str(k)): _REDACTED if _PRIVATE_KEY.search(str(k)) else self._clean(v)
                for k, v in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [self._clean(v) for v in value]
        if value is None or isinstance(value, (bool, int, float)):
            return value
        return self._redact(str(value))

    def formatException(self, ei: Any) -> str:
        return self._redact(safe_trace(ei[1], ei[2])) if isinstance(ei[1], BaseException) else "Unknown exception"

    def _payload(self, record: logging.LogRecord) -> dict[str, Any]:
        external = _EXTERNAL.get(record.name.partition(".")[0])
        section = external or getattr(record, "section", None) or section_for(app_path(record.pathname))
        # PTB and asyncio can embed complete updates, bot URLs and request data even in warnings.
        message = "External library diagnostic" if external else record.getMessage()
        payload = {
            "ts": datetime.fromtimestamp(record.created, self._tz).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": self._redact(record.name),
            "section": self._redact(section),
            "msg": self._redact(message),
        }
        if not external:
            for key in _FIELDS:
                value = getattr(record, key, None)
                if value is not None:
                    payload[key] = self._clean(value)
        else:
            payload["location"] = self._redact(f"{record.module}.py:{record.lineno}")
            payload["function"] = self._redact(record.funcName or "")
        if trace := getattr(record, "trace", None):
            payload["exc"] = self._redact(trace)
        elif record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return payload


class SecretRedactingFormatter(_ServiceFormatter):
    def format(self, record: logging.LogRecord) -> str:
        if self._custom_format:
            return self._redact(super().format(record))
        fields = self._payload(record)
        timestamp = fields.pop("ts").replace("T", " ")
        level = fields.pop("level")
        section = fields.pop("section")
        message = fields.pop("msg")
        fields.pop("logger")
        if "user_id" in fields and "user_id=" in message:
            fields.pop("user_id")
        trace = fields.pop("exc", "")
        result = f"{timestamp} | {level:<8} | {section:<14} | {message}"
        if fields:
            result += " | " + " ".join(f"{key}={value}" for key, value in fields.items())
        if trace:
            result += f" | trace={trace}"
        return result


class JsonLogFormatter(_ServiceFormatter):
    def format(self, record: logging.LogRecord) -> str:
        return json.dumps(self._payload(record), ensure_ascii=False)


def configure_logging(
    *,
    level: str | None = None,
    use_json: bool | None = None,
    force: bool = False,
    secrets: Iterable[str] | None = None,
    tz: tzinfo = timezone.utc,
) -> None:
    root = logging.getLogger()
    if getattr(root, "_maintbot_configured", False) and not force:
        return
    use_json = (
        use_json if use_json is not None else os.getenv("LOG_JSON", "").strip().lower() in {"1", "true", "yes", "on"}
    )
    level = (level if level is not None else os.getenv("LOG_LEVEL", "INFO")).strip().upper() or "INFO"
    handler = logging.StreamHandler()
    formatter = JsonLogFormatter if use_json else SecretRedactingFormatter
    handler.setFormatter(formatter(secrets=secrets, tz=tz))
    root.handlers[:] = [handler]
    try:
        root.setLevel(level)
    except ValueError:
        root.setLevel("INFO")
    for library in _EXTERNAL:
        logging.getLogger(library).setLevel(max(root.level, logging.WARNING))
    root._maintbot_configured = True  # type: ignore[attr-defined]


logger = logging.getLogger("maint-bot")

__all__ = ["JsonLogFormatter", "SecretRedactingFormatter", "configure_logging", "logger"]
