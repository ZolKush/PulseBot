"""Telegram transport retries and polling diagnostics, independent of application updates."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import httpx
from telegram.error import BadRequest, NetworkError, TimedOut
from telegram.request import BaseRequest, HTTPXRequest, RequestData

from ..runtime.logging import logger
from ..runtime.network import log_network_failure, network_reason
from .telegram_rate import flood_wait_remaining

_RETRY_DELAYS = (0.3, 1.0)
_CONNECT_BUDGET = 8.0
_MANAGED = ContextVar("telegram_delivery_managed", default=False)
_OPERATIONS = {
    "answerCallbackQuery",
    "deleteMessage",
    "deleteMessages",
    "deleteWebhook",
    "editMessageReplyMarkup",
    "editMessageText",
    "getFile",
    "getMe",
    "sendDocument",
    "sendMessage",
    "sendPhoto",
}


@contextmanager
def managed_delivery() -> Iterator[None]:
    """Leave subsequent attempts and access checks to the delivery owner."""
    token = _MANAGED.set(True)
    try:
        yield
    finally:
        _MANAGED.reset(token)


class _InvalidResponse(NetworkError):
    """The gateway did not return a Telegram API response."""


class _BotAPIRequest(HTTPXRequest):
    @staticmethod
    def parse_json_payload(payload: bytes) -> dict[str, Any]:
        # PTB's default decoder logs the entire invalid payload and a trace on every gateway error.
        try:
            data = json.loads(payload.decode("utf-8", "replace"))
        except (ValueError, RecursionError):
            raise _InvalidResponse("Invalid Telegram response") from None
        if not isinstance(data, dict):
            raise _InvalidResponse("Invalid Telegram response")
        return data


def is_network_failure(error: object) -> bool:
    # PTB also wraps unexpected backend exceptions in NetworkError. Keep those visible to staff.
    if not isinstance(error, NetworkError) or isinstance(error, BadRequest):
        return False
    cause = error.__cause__
    return cause is None or isinstance(
        cause,
        (
            _InvalidResponse,
            httpx.NetworkError,
            httpx.TimeoutException,
            httpx.RemoteProtocolError,
            httpx.ProxyError,
            ConnectionError,
            TimeoutError,
        ),
    )


@dataclass(frozen=True)
class _Attempt:
    operation: str
    attempts: int
    duration_ms: int


def log_request_failure(error: NetworkError, **fields: Any) -> None:
    attempt = getattr(error, "_maintbot_attempt", None)
    if isinstance(attempt, _Attempt):
        fields.update(vars(attempt))
    cause = error.__cause__
    if isinstance(cause, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
        message = "Could not connect to Telegram. Request was not sent"
    else:
        message = "Telegram request failed. Delivery uncertain, no automatic replay"
    log_network_failure(logging.ERROR, message, error, **fields)


class TelegramRequest(_BotAPIRequest):
    """Only reconnect before a request could have been sent. Never replay a handler."""

    def __init__(self, *, connect_timeout: float = 5.0, **kwargs: Any) -> None:
        super().__init__(connect_timeout=connect_timeout, **kwargs)
        self._connect_timeout = connect_timeout

    async def do_request(
        self,
        url: str,
        method: str,
        request_data: RequestData | None = None,
        read_timeout: Any = BaseRequest.DEFAULT_NONE,
        write_timeout: Any = BaseRequest.DEFAULT_NONE,
        connect_timeout: Any = BaseRequest.DEFAULT_NONE,
        pool_timeout: Any = BaseRequest.DEFAULT_NONE,
    ) -> tuple[int, bytes]:
        endpoint = url.rsplit("/", 1)[-1]
        operation = endpoint if endpoint in _OPERATIONS else "request"
        started = time.monotonic()
        default = connect_timeout is BaseRequest.DEFAULT_NONE or connect_timeout is None
        budget = _CONNECT_BUDGET if default else min(_CONNECT_BUDGET, float(connect_timeout))
        deadline = started + budget
        timeout = min(self._connect_timeout, budget) if default else budget
        attempt = 1
        while True:
            try:
                status, body = await super().do_request(
                    url, method, request_data, read_timeout, write_timeout, timeout, pool_timeout
                )
            except NetworkError as error:
                # Preserve the exact PTB exception and cause for its caller. No requests or payloads.
                elapsed = round((time.monotonic() - started) * 1000)
                vars(error)["_maintbot_attempt"] = _Attempt(operation, attempt, elapsed)
                cause = error.__cause__
                if not isinstance(cause, (httpx.ConnectError, httpx.ConnectTimeout)) or _MANAGED.get():
                    raise
                reason = network_reason(cause)
                if reason == "certificate_verification" or attempt > len(_RETRY_DELAYS):
                    raise
                delay = _RETRY_DELAYS[attempt - 1]
                if time.monotonic() + delay >= deadline or flood_wait_remaining():
                    raise
                log_network_failure(
                    logging.WARNING if attempt == 1 else logging.DEBUG,
                    "Connection failed before sending to Telegram. Retrying",
                    cause,
                    section="Telegram",
                    action="telegram_retry",
                    operation=operation,
                    reason=reason,
                    attempts=attempt,
                    retry_sec=delay,
                    duration_ms=elapsed,
                )
                await asyncio.sleep(delay)
                timeout = min(timeout, deadline - time.monotonic())
                if timeout <= 0 or flood_wait_remaining():
                    raise
                attempt += 1
                continue
            if status >= 500:
                logger.warning(
                    "Telegram API returned a server error. Request not replayed",
                    extra={
                        "section": "Telegram",
                        "action": "telegram_http_error",
                        "operation": operation,
                        "http_status": status,
                        "attempts": attempt,
                        "duration_ms": round((time.monotonic() - started) * 1000),
                    },
                )
            elif attempt > 1 and 200 <= status < 300:
                logger.info(
                    "Telegram request succeeded after reconnection",
                    extra={
                        "section": "Telegram",
                        "action": "telegram_recovered",
                        "operation": operation,
                        "attempts": attempt,
                        "duration_ms": round((time.monotonic() - started) * 1000),
                    },
                )
            return status, body


class PollingHealth:
    """One outage per application. PTB alone controls long-poll retries and backoff."""

    def __init__(self) -> None:
        self._failures = 0
        self._started = self._last_warning = 0.0
        self.status: int | None = None

    def failed(self, error: NetworkError) -> None:
        now = time.monotonic()
        self._failures += 1
        if self._failures == 1:
            self._started = now
        elif now - self._last_warning < 60:
            return
        self._last_warning = now
        log_network_failure(
            logging.WARNING,
            "Update polling interrupted. Telegram client will reconnect"
            if self._failures == 1
            else "Update polling still unavailable. Reconnection attempts continue",
            error,
            section="Telegram",
            action="polling",
            failed=self._failures,
            http_status=self.status,
            reason="http" if self.status else network_reason(error),
            duration_ms=round((now - self._started) * 1000),
        )

    def restored(self) -> None:
        if self._failures:
            logger.info(
                "Update polling restored",
                extra={
                    "section": "Telegram",
                    "action": "polling_restored",
                    "failed": self._failures,
                    "duration_ms": round((time.monotonic() - self._started) * 1000),
                },
            )
            self._failures = 0


class PollingRequest(_BotAPIRequest):
    """PTB handles timeouts internally and omits the HTTP status from NetworkError."""

    def __init__(self, health: PollingHealth, **kwargs: Any) -> None:
        super().__init__(connection_pool_size=1, **kwargs)
        self.health = health

    async def do_request(self, *args: Any, **kwargs: Any) -> tuple[int, bytes]:
        self.health.status = None
        try:
            status, body = await super().do_request(*args, **kwargs)
        except TimedOut as error:
            self.health.failed(error)
            raise
        if status >= 400:
            self.health.status = status
        return status, body
