"""Small HTTP/1 listener behind Nginx, owned by the polling application."""

from __future__ import annotations

import asyncio
import html
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from urllib.parse import urlsplit

import h11
import httpx

from ..runtime.http_listener import HTTPListener, Response
from .verification import VerificationError, verify

_LOG = logging.getLogger(__name__)
_BODY_LIMIT = 24 * 1024
_ASSETS = Path(__file__).with_name("static")
_CSP = (
    "default-src 'none'; script-src 'self' https://telegram.org https://challenges.cloudflare.com; "
    "frame-src https://challenges.cloudflare.com; style-src 'self' 'unsafe-inline'; "
    "connect-src 'self' https://challenges.cloudflare.com; base-uri 'none'; form-action 'none'; "
    "frame-ancestors https://web.telegram.org https://*.web.telegram.org"
)


class CaptchaServer(HTTPListener):
    def __init__(
        self,
        *,
        url: str,
        site_key: str,
        secret_key: str,
        bot_token: str,
        on_verified: Callable[[int], Awaitable[None]],
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        super().__init__(self._route, body_limit=_BODY_LIMIT, headers=((b"content-security-policy", _CSP.encode()),))
        self._origin = url.rstrip("/")
        self._hostname = urlsplit(url).hostname or ""
        self._bot_token = bot_token
        self._secret = secret_key
        self._on_verified = on_verified
        self._http = httpx.AsyncClient(timeout=6, trust_env=False, transport=transport)
        self._recent: deque[float] = deque()
        page = (_ASSETS / "index.html").read_text(encoding="utf-8")
        self._assets = {
            b"/": (b"text/html; charset=utf-8", page.replace("{{SITE_KEY}}", html.escape(site_key)).encode()),
            b"/app.css": (b"text/css; charset=utf-8", (_ASSETS / "app.css").read_bytes()),
            b"/app.js": (b"text/javascript; charset=utf-8", (_ASSETS / "app.js").read_bytes()),
        }

    async def start(self, host: str, port: int) -> None:
        try:
            await super().start(host, port)
        except BaseException:
            await self._http.aclose()
            raise

    async def close(self) -> None:
        try:
            await super().close()
        finally:
            await self._http.aclose()

    async def _route(self, request: h11.Request, body: bytes) -> Response:
        path = request.target.partition(b"?")[0]
        if request.method == b"GET" and path in self._assets:
            mime, content = self._assets[path]
            return 200, mime, content
        if request.target != b"/verify" or request.method != b"POST":
            raise VerificationError(404)
        headers = dict(request.headers)
        if headers.get(b"origin") != self._origin.encode("ascii"):
            raise VerificationError(403)
        if headers.get(b"content-type", b"").partition(b";")[0].lower() != b"application/json":
            raise VerificationError(415)
        now = time.monotonic()
        while self._recent and self._recent[0] <= now - 1:
            self._recent.popleft()
        if len(self._recent) >= 32:
            raise VerificationError(429)
        self._recent.append(now)
        user_id = await verify(
            body, bot_token=self._bot_token, secret=self._secret, hostname=self._hostname, client=self._http
        )
        _LOG.info("Registration check passed", extra={"user_id": user_id, "action": "captcha_passed"})
        try:
            await asyncio.wait_for(self._on_verified(user_id), timeout=8)
        except Exception:
            _LOG.warning("Could not deliver registration prompt after captcha verification")
            return 200, b"application/json", b'{"continued":false}'
        return 200, b"application/json", b'{"continued":true}'
