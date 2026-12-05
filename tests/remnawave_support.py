"""Synthetic RemnaWave REST contract and helpers shared by feature tests."""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock

import httpx

from app import storage
from app.config import SETTINGS
from app.config.remnawave import RemnaWaveTemplate
from app.persistence.remnawave import RemnaWaveStore
from app.remnawave.client import PanelClient
from app.remnawave.models import PanelUser, utc_iso
from app.remnawave.queue import enqueue_payment
from app.remnawave.runtime import Integration
from app.subscriptions.requests.operations import create_request
from tests.product_support import _admin, _user

BASE_URL = "https://panel.example.test"
TOKEN = "synthetic-panel-auth"
HOOK_SECRET = "SyntheticSigningKeyForMockPanel00"
SQUAD_ID = "46b1aebb-9a9f-4504-b78a-85da471de915"
TEMPLATE = RemnaWaveTemplate(
    traffic_limit_bytes=4321, traffic_limit_strategy="MONTH_ROLLING", hwid_device_limit=7, internal_squads=[SQUAD_ID]
)


def future(days: int = 20) -> datetime:
    return datetime.now(timezone.utc) + timedelta(days=days)


def panel_user(
    user_id: int = 19,
    telegram_id: int | None = 42,
    *,
    name: str = "panel_user",
    short: str = "PrivateShortToken",
    status: str = "ACTIVE",
    expiry: datetime | None = None,
) -> dict[str, Any]:
    timestamp = "2024-01-03T08:12:04.000Z"
    return {
        "id": user_id,
        "username": name,
        "shortUuid": short,
        "subscriptionUrl": f"https://sub.example.test/q/{short}",
        "telegramId": telegram_id,
        "expireAt": utc_iso(expiry or future()),
        "updatedAt": timestamp,
        "createdAt": timestamp,
        "status": status,
        "trafficLimitBytes": 0,
        "trafficLimitStrategy": "NO_RESET",
        "hwidDeviceLimit": 0,
        "userTraffic": {"usedTrafficBytes": 1024**3, "lifetimeUsedTrafficBytes": 1024**3 + 10},
        "trojanPassword": "synthetic-protocol-secret",
        "description": "extra-locally-unneeded",
        "activeInternalSquads": [{"uuid": SQUAD_ID}],
        "externalSquadUuid": None,
    }


class MockPanel:
    def __init__(self, *users: dict[str, Any]) -> None:
        self.users = {user["id"]: copy.deepcopy(user) for user in users}
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.writes: list[tuple[str, dict[str, Any]]] = []
        self.device_counts: dict[int, int] = {}
        self.hwid_settings: dict[str, Any] | None = None
        self.offline = False
        self.lose_response = False
        self.after_write_status: int | None = None
        self.before: Any = None
        self.version = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def client(self) -> PanelClient:
        return PanelClient(BASE_URL, TOKEN, timeout=1, transport=httpx.MockTransport(self.respond))

    def observe(self, user_id: int) -> PanelUser:
        return PanelUser.model_validate(self.users[user_id])

    def replace(self, user_id: int, **fields: Any) -> None:
        self.version += timedelta(seconds=1)
        self.users[user_id].update(**fields, updatedAt=utc_iso(self.version))

    @staticmethod
    def ok(data: object, status: int = 200) -> httpx.Response:
        return httpx.Response(status, json={"response": data})

    @staticmethod
    def missing() -> httpx.Response:
        return httpx.Response(404, json={"errorCode": "A025"})

    async def respond(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        method, path, params = request.method, request.url.path, dict(request.url.params)
        self.calls.append((method, path, params))
        if self.before:
            response = self.before(request)
            if response is not None:
                return response
        if self.offline:
            raise httpx.ConnectError("sensitive exception detail", request=request)
        if self.after_write_status and self.writes and method == "GET":
            status, self.after_write_status = self.after_write_status, None
            return httpx.Response(status)
        if path == "/api/users/stream":
            limit, cursor = int(params["size"]), int(params.get("cursor", "0"))
            users = [
                user
                for key, user in sorted(self.users.items())
                if key > cursor and ("telegramId" not in params or user["telegramId"] == int(params["telegramId"]))
            ]
            has_more = len(users) > limit
            return self.ok(
                {
                    "users": users[:limit],
                    "hasMore": has_more,
                    "nextCursor": str(users[limit - 1]["id"]) if has_more else None,
                }
            )
        if path.startswith("/api/hwid/devices/"):
            return self.ok(
                {
                    "total": self.device_counts.get(int(path.rsplit("/", 1)[-1]), 0),
                    "devices": [{"hwid": "synthetic-private-hardware-id"}],
                }
            )
        if path == "/api/subscription-settings":
            return self.ok({"hwidSettings": self.hwid_settings, "responseRules": "irrelevant-settings"})
        if path.startswith("/api/users/by-username/"):
            username = path.rsplit("/", 1)[-1]
            row = next((user for user in self.users.values() if user["username"] == username), None)
            return self.ok(row) if row else self.missing()
        if path.startswith("/api/users/"):
            row = self.users.get(int(path.rsplit("/", 1)[-1]))
            return self.ok(row) if row else self.missing()
        assert path == "/api/users" and method in {"PATCH", "POST"}
        body = json.loads(request.content)
        self.writes.append((method, body))
        if method == "PATCH":
            uid = body.pop("id")
            if uid not in self.users:
                return self.missing()
            status = self.users[uid]["status"]
            values = dict(body)
            if status == "EXPIRED" and "expireAt" in body:
                values["status"] = "ACTIVE"
            self.replace(uid, **values)
            body["id"] = uid
        else:
            if any(row["username"] == body["username"] for row in self.users.values()):
                return httpx.Response(409, json={"errorCode": "duplicate"})
            uid = max(self.users, default=0) + 1
            row = panel_user(uid, body["telegramId"], name=body["username"], short=f"mockNewLink{uid}")
            row["hwidDeviceLimit"] = None
            if "hwidDeviceLimit" in body and body["hwidDeviceLimit"] is None:
                return httpx.Response(400)
            row.update(body)
            self.users[uid] = row
        if self.lose_response:
            self.lose_response = False
            raise httpx.ReadTimeout("sensitive body from lost response", request=request)
        return self.ok(self.users[uid], 201 if method == "POST" else 200)


def configure(monkeypatch, *, enabled: bool = True) -> None:
    monkeypatch.setattr(SETTINGS, "REMNAWAVE_ENABLED", enabled)
    monkeypatch.setattr(SETTINGS, "REMNAWAVE_BASE_URL", BASE_URL)
    monkeypatch.setattr(SETTINGS, "REMNAWAVE_TEMPLATE", TEMPLATE if enabled else None)


def runtime(panel: MockPanel, *, enabled: bool = True, webhook: bool = False) -> Integration:
    return Integration(
        panel.client(),
        RemnaWaveStore(storage.storage_data_dir()),
        enabled=enabled,
        webhook_secret=HOOK_SECRET if webhook else None,
    )


async def seed(*, user_id: int = 42, **fields: Any) -> None:
    await storage.upsert_user_meta(1, _admin(1, admin_level="owner"))
    await storage.upsert_user_meta(2, _admin(2))
    await storage.upsert_user_meta(user_id, {**_user(user_id), **fields})


async def payment(uid: int = 42, *, kind: str = "purchase", actor_id: int = 1, months: int = 3) -> int:
    def queue(config: storage.UserData) -> int:
        request = create_request(config, kind=kind, user_id=uid, status="payment_reported")
        request.update(remnawave_period=True, period_months=months)
        assert enqueue_payment(config, request, actor_id) == "queued"
        return request["id"]

    return await storage.update_user_data(queue)


def context() -> Any:
    return type("Context", (), {"bot": AsyncMock()})()
