"""Safe transport diagnostics. Never format request URLs, responses or exception arguments."""

from __future__ import annotations

import logging
import secrets
import socket
import ssl
from typing import Any

import httpx

from .diagnostics import causes, exception_name, frames, safe_trace
from .logging import logger


def network_reason(error: BaseException) -> str:
    chain = tuple(causes(error))
    if any(isinstance(exc, ssl.SSLCertVerificationError) for exc in chain):
        return "certificate_verification"
    if any(isinstance(exc, socket.gaierror) for exc in chain):
        return "dns"
    if any(isinstance(exc, ssl.SSLError) for exc in chain) or any(
        name == "start_tls" for exc in chain for _, _, name in frames(exc.__traceback__)
    ):
        return "tls"
    for kind, reason in (
        (httpx.HTTPStatusError, "http"),
        (httpx.PoolTimeout, "pool_timeout"),
        (httpx.ReadTimeout, "read_timeout"),
        (httpx.WriteTimeout, "write_timeout"),
        (httpx.ConnectTimeout, "connect_timeout"),
        (httpx.ReadError, "read"),
        (httpx.WriteError, "write"),
        (httpx.RemoteProtocolError, "remote_protocol"),
        (ConnectionError, "tcp"),
        (httpx.ConnectError, "connect"),
        (TimeoutError, "timeout"),
    ):
        if any(isinstance(exc, kind) for exc in chain):
            return reason
    return "network"


def log_network_failure(level: int, message: str, error: BaseException, **fields: Any) -> None:
    """Keep normal service logs short and disclose only safe coordinates at DEBUG."""
    if "error_id" not in fields:
        fields["error_id"] = "ERR-" + secrets.token_hex(4).upper()
    fields.setdefault("error_type", exception_name(error))
    if "reason" not in fields:
        fields["reason"] = network_reason(error)
    if isinstance(error, httpx.HTTPStatusError):
        fields["http_status"] = error.response.status_code
    if logger.isEnabledFor(logging.DEBUG):
        fields["trace"] = safe_trace(error, error.__traceback__)
    logger.log(level, message, extra=fields)
