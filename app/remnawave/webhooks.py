"""HMAC-authenticated webhook intake. Persist only replay digest and numeric user id."""

from __future__ import annotations

import hashlib
import hmac
import json
import time

import h11

from ..persistence.remnawave import RemnaWaveStore
from ..runtime.http_listener import HTTPError, HTTPListener, Response
from .models import MAX_API_INTEGER, utc_datetime

WEBHOOK_PATH = b"/remnawave/webhook"
_USER_EVENTS = frozenset(
    {
        "user.created",
        "user.modified",
        "user.deleted",
        "user.disabled",
        "user.enabled",
        "user.expired",
        "user.limited",
        "user.revoked",
        "user.traffic_reset",
        "user.bandwidth_usage_threshold_reached",
    }
)
_HWID_EVENTS = frozenset({"user_hwid_devices.added", "user_hwid_devices.deleted"})


def signed_user_id(request: h11.Request, body: bytes, secret: bytes, *, now: float) -> int | None:
    headers = dict(request.headers)
    if headers.get(b"content-type", b"").partition(b";")[0].strip().lower() != b"application/json":
        raise HTTPError(415)
    signature = hmac.new(secret, body, hashlib.sha256).hexdigest().encode("ascii")
    supplied = request.headers
    values = [value for key, value in supplied if key == b"x-remnawave-signature"]
    if len(values) != 1 or not hmac.compare_digest(signature, values[0]):
        raise HTTPError(403)
    try:
        payload = json.loads(body)
        stamp = payload["timestamp"]
        age = now - utc_datetime(stamp).timestamp()
        if not -30 <= age <= 300 or headers.get(b"x-remnawave-timestamp") != stamp.encode("ascii"):
            raise HTTPError(403)
        event, scope = payload["event"], payload["scope"]
        if scope == "user" and event in _USER_EVENTS:
            uid = payload["data"]["id"]
        elif scope == "user_hwid_devices" and event in _HWID_EVENTS:
            uid = payload["data"]["user"]["id"]
        else:
            return None
        if type(uid) is not int or not 1 <= uid <= MAX_API_INTEGER:
            raise ValueError("invalid id")
        return uid
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
        raise HTTPError(400) from None


class WebhookServer(HTTPListener):
    def __init__(self, store: RemnaWaveStore, secret: str) -> None:
        super().__init__(self._route, body_limit=64 * 1024)
        self._store = store
        self._secret = secret.encode("ascii")

    async def _route(self, request: h11.Request, body: bytes) -> Response:
        if request.target != WEBHOOK_PATH or request.method != b"POST":
            raise HTTPError(404)
        uid = signed_user_id(request, body, self._secret, now=time.time())
        if uid is not None:
            await self._store.receive(hashlib.sha256(body).digest(), uid)
        return 200, b"application/json", b"{}"
