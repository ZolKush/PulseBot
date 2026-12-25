"""Async JSON client for the supported RemnaWave Panel endpoints."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, TypeVar
from urllib.parse import quote

import httpx
from pydantic import ValidationError

from .models import APIModel, CreateUser, DeviceTotal, HwidSettings, PanelUser, SubscriptionSettings, UsersPage, utc_iso

PAGE_SIZE = 250
MAX_CONNECTIONS = 4
_MAX_PAGES = 4000
_RESPONSE_LIMIT = 8 * 1024 * 1024
Model = TypeVar("Model", bound=APIModel)


class PanelError(Exception):
    def __init__(self, code: str, *, temporary: bool = False, unsent: bool = False, delay: float = 0):
        super().__init__(code)
        self.code = code
        self.temporary = temporary
        self.unsent = unsent
        self.delay = delay


def _retry_after(value: str) -> float:
    try:
        seconds = (
            float(int(value))
            if value.isascii() and value.isdigit()
            else (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        )
    except (ValueError, TypeError, OverflowError):
        return 0
    return min(max(seconds, 0), 86400)


class PanelClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.source = hashlib.sha256(base_url.encode()).hexdigest()
        self.timeout = timeout
        self.latency_ms: int | None = None
        self._not_before = 0.0
        self._connections = asyncio.Semaphore(MAX_CONNECTIONS)
        self._http = httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=timeout,
            limits=httpx.Limits(
                max_connections=MAX_CONNECTIONS, max_keepalive_connections=MAX_CONNECTIONS, keepalive_expiry=30
            ),
            trust_env=False,
            transport=transport,
        )

    async def close(self) -> None:
        await self._http.aclose()

    async def _fetch(
        self,
        method: str,
        path: str,
        model: type[Model],
        *,
        params: dict[str, str] | None = None,
        body: object = None,
        allow_missing: bool = False,
    ) -> Model | None:
        async with self._connections:
            wait = self._not_before - time.monotonic()
            if wait > 0:
                raise PanelError("rate_limited", temporary=True, unsent=True, delay=wait)
            started = time.monotonic()
            try:
                return await asyncio.wait_for(
                    self._request(method, path, model, params=params, body=body, allow_missing=allow_missing),
                    timeout=self.timeout,
                )
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
                raise PanelError("connection", temporary=True, unsent=True) from None
            except (httpx.RequestError, asyncio.TimeoutError):
                raise PanelError("connection", temporary=True) from None
            finally:
                self.latency_ms = round((time.monotonic() - started) * 1000)

    async def _request(
        self,
        method: str,
        path: str,
        model: type[Model],
        *,
        params: dict[str, str] | None,
        body: object,
        allow_missing: bool,
    ) -> Model | None:
        async with self._http.stream(method, path, params=params, json=body) as response:
            status = response.status_code
            if status in {401, 403}:
                raise PanelError("authorization", unsent=True)
            if status == 429:
                delay = _retry_after(response.headers.get("Retry-After", "")) or 30
                self._not_before = max(self._not_before, time.monotonic() + delay)
                raise PanelError("rate_limited", temporary=True, unsent=True, delay=delay)
            if status >= 500 or status == 408:
                raise PanelError("server", temporary=True)
            create_rejected = method == "POST" and path == "/api/users" and status == 400
            if status not in {200, 201, 404} and not create_rejected:
                raise PanelError("rejected", unsent=status in {400, 409, 422})
            data = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=16384):
                data.extend(chunk)
                if len(data) > _RESPONSE_LIMIT:
                    if create_rejected:
                        raise PanelError("rejected", unsent=True)
                    raise PanelError("response_too_large")
            if create_rejected:
                try:
                    error = json.loads(data)
                except (ValueError, RecursionError):
                    error = None
                if isinstance(error, dict) and error.get("errorCode") == "A019":
                    raise PanelError("username_taken", unsent=True)
                raise PanelError("rejected", unsent=True)
            try:
                raw = json.loads(data)
                if status == 404:
                    if allow_missing and isinstance(raw, dict) and raw.get("errorCode") == "A025":
                        return None
                    raise PanelError("unexpected_not_found")
                if not isinstance(raw, dict):
                    raise ValueError("invalid envelope")
                return model.model_validate(raw.get("response"))
            except (ValidationError, ValueError, RecursionError, OverflowError):
                raise PanelError("invalid_response") from None

    async def list_users(self, *, telegram_id: int | None = None) -> list[PanelUser]:
        params = {"size": str(PAGE_SIZE)}
        if telegram_id is not None:
            params["telegramId"] = str(telegram_id)
        users: list[PanelUser] = []
        cursor = 0
        for _ in range(_MAX_PAGES):
            page = await self._fetch("GET", "/api/users/stream", UsersPage, params=params)
            if page is None:
                raise PanelError("invalid_pagination")
            ids = [user.id for user in page.users]
            if (
                len(ids) > PAGE_SIZE
                or ids != sorted(set(ids))
                or (ids and ids[0] <= cursor)
                or (telegram_id is not None and any(user.telegram_id != telegram_id for user in page.users))
            ):
                raise PanelError("invalid_pagination")
            users.extend(page.users)
            if not page.has_more and page.next_cursor is None:
                return users
            if not page.has_more or len(ids) != PAGE_SIZE or page.next_cursor != str(ids[-1]):
                raise PanelError("invalid_pagination")
            cursor = ids[-1]
            params["cursor"] = str(cursor)
        raise PanelError("pagination_limit")

    async def probe(self) -> None:
        page = await self._fetch("GET", "/api/users/stream", UsersPage, params={"size": "1"})
        if page and page.users:
            sample = page.users[0]
            await self.get_user(sample.id)
            await self.by_username(sample.username)
            await self.count_devices(sample.id)

    async def get_user(self, user_id: int) -> PanelUser | None:
        user = await self._fetch("GET", f"/api/users/{user_id}", PanelUser, allow_missing=True)
        if user is not None and user.id != user_id:
            raise PanelError("invalid_response")
        return user

    async def by_username(self, username: str) -> PanelUser | None:
        user = await self._fetch(
            "GET", f"/api/users/by-username/{quote(username, safe='')}", PanelUser, allow_missing=True
        )
        if user is not None and user.username != username:
            raise PanelError("invalid_response")
        return user

    async def count_devices(self, user_id: int) -> int:
        result = await self._fetch("GET", f"/api/hwid/devices/{user_id}", DeviceTotal)
        if result is None:
            raise PanelError("invalid_response")
        return result.total

    async def get_hwid_settings(self) -> HwidSettings | None:
        result = await self._fetch("GET", "/api/subscription-settings", SubscriptionSettings)
        if result is None:
            raise PanelError("invalid_response")
        return result.hwid_settings

    async def create(self, body: CreateUser) -> PanelUser:
        result = await self._fetch("POST", "/api/users", PanelUser, body=body)
        if result is None:
            raise PanelError("invalid_response")
        return result

    async def patch_expiry(self, user_id: int, expires_at: datetime) -> PanelUser:
        return await self._patch(user_id, {"expireAt": utc_iso(expires_at)})

    async def patch_telegram(self, user_id: int, telegram_id: int) -> PanelUser:
        return await self._patch(user_id, {"telegramId": telegram_id})

    async def _patch(self, user_id: int, fields: dict[str, Any]) -> PanelUser:
        result = await self._fetch("PATCH", "/api/users", PanelUser, body={"id": user_id, **fields})
        if result is None or result.id != user_id:
            raise PanelError("invalid_response")
        return result
