"""Bounded read-only JSON-RPC requests on the caller's existing Zabbix client."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from ...runtime.logging import logger
from ...runtime.network import log_network_failure, network_reason

_READ_METHODS = {"apiinfo.version", "host.get", "item.get", "problem.get", "trigger.get", "event.get"}
_RETRY_DELAY = 0.5
_TIMEOUT = 15.0


class ZabbixError(Exception):
    """Safe to log. Never includes credentials, response data or host URLs."""


def _retryable(error: Exception) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code in {502, 503, 504} and "Retry-After" not in error.response.headers
    return (
        isinstance(
            error,
            (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadError, httpx.ReadTimeout, httpx.RemoteProtocolError),
        )
        and network_reason(error) != "certificate_verification"
    )


async def read_rpc(method: str, post: Callable[[], Awaitable[bytearray]]) -> Any:
    if method not in _READ_METHODS:
        raise ZabbixError("Unsupported Zabbix read operation")
    started = time.monotonic()
    attempts = 1

    def fields() -> dict[str, Any]:
        return {
            "section": "Zabbix",
            "operation": method,
            "attempts": attempts,
            "duration_ms": round((time.monotonic() - started) * 1000),
        }

    async def read() -> bytearray:
        nonlocal attempts
        try:
            return await post()
        except httpx.HTTPError as error:
            if not _retryable(error) or time.monotonic() - started + _RETRY_DELAY >= _TIMEOUT:
                raise
            log_network_failure(
                logging.WARNING,
                "Zabbix API read failed. Retrying",
                error,
                action="zabbix_retry",
                retry_sec=_RETRY_DELAY,
                **fields(),
            )
        await asyncio.sleep(_RETRY_DELAY)
        attempts += 1
        return await post()

    try:
        payload = await asyncio.wait_for(read(), timeout=_TIMEOUT)
        envelope = json.loads(payload)
    except (httpx.HTTPError, OSError, asyncio.TimeoutError) as exc:
        log_network_failure(
            logging.ERROR,
            "Zabbix API read failed. No further attempts",
            exc,
            action="zabbix_request_failed",
            **fields(),
        )
        if isinstance(exc, httpx.HTTPStatusError):
            raise ZabbixError(f"{method} returned HTTP {exc.response.status_code}") from None
        raise ZabbixError(f"{method} failed ({type(exc).__name__})") from None
    except (httpx.InvalidURL, ValueError, RecursionError) as exc:
        raise ZabbixError(f"{method} failed ({type(exc).__name__})") from None
    if not isinstance(envelope, dict) or envelope.get("jsonrpc") != "2.0" or envelope.get("id") != 1:
        raise ZabbixError(f"{method} returned an invalid JSON-RPC envelope")
    if "error" in envelope:
        error = envelope["error"]
        code = error.get("code") if isinstance(error, dict) else None
        detail = f" {code}" if type(code) is int else ""
        raise ZabbixError(f"{method} returned JSON-RPC error{detail}")
    if attempts > 1:
        logger.info("Zabbix API read succeeded after retry", extra={"action": "zabbix_retry_succeeded", **fields()})
    return envelope.get("result")
