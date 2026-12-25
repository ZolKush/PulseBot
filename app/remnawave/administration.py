"""Restricted operator use cases for the existing Telegram administration menu."""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..storage import UserData, authorized_users_snapshot, service_requests_snapshot, update_user_data
from ..users.staff import is_billing_exempt_meta
from .access import owner
from .account_state import RESERVED_USERNAME, availability, managed, previously_issued
from .client import PanelError
from .migration import BindingConflict, Preview, render_report
from .queue import OPERATION, PENDING, enqueue_manual, pending_requests, save_operation, username_in_use
from .runtime import Integration
from .usernames import check_panel_username, validate_username


@dataclass(frozen=True)
class OwnerAction:
    actor_id: int
    kind: str
    value: int
    remote_id: int | None = None
    previous_id: int | None = None
    end: datetime | None = None
    username: str | None = None


class Administration:
    def __init__(self, integration: Integration) -> None:
        self.integration = integration
        self._preview: Preview | None = None
        self._preview_result: dict[int, str] | None = None
        self._preview_error: str | None = None
        self._action: tuple[str, float, OwnerAction] | None = None
        self._probe_ok: bool | None = None

    async def metrics(self, actor_id: int) -> dict[str, Any]:
        owner(actor_id)
        bot = self.integration
        control = await bot.store.read_control()
        owner(actor_id)
        profiles = authorized_users_snapshot(fields=("remnawave_id", "remnawave_issue"))
        inspected = self._preview.panel_only if self._preview and self._preview.actor_id == actor_id else None
        operations = pending_requests(service_requests_snapshot(status=PENDING))
        oldest = max(0, int(time.time() - operations[0][OPERATION]["created_at"])) if operations else 0
        return {
            **control,
            "connected": bot.sync.connected if bot.enabled else self._probe_ok,
            "latency_ms": bot.client.latency_ms,
            "enabled": bot.enabled,
            "storage_ready": bot.storage_ready,
            "paused": bot.paused,
            "available": availability.is_fresh(),
            "webhook_enabled": bot.webhook is not None,
            "webhook_listening": bot.webhook_listening,
            "linked": sum(managed(meta) for meta in profiles.values()),
            "unlinked": (
                len(bot.sync.unlinked)
                if control.get("last_success") and bot.sync.connected
                else (len(inspected) if inspected is not None else None)
            ),
            "issues": sum(bool(meta.get("remnawave_issue")) for meta in profiles.values()),
            "pending": len(operations),
            "held": sum(bool(row[OPERATION].get("conflict")) for row in operations),
            "errors": bot.sync.failures,
            "total_errors": bot.sync.errors,
            "oldest_operation_seconds": oldest,
        }

    async def probe(self, actor_id: int) -> int | None:
        owner(actor_id)
        async with self.integration.sync.lock:
            owner(actor_id)
            try:
                await self.integration.client.probe()
            except PanelError:
                self._probe_ok = False
                raise
            self._probe_ok = True
            owner(actor_id)
            return self.integration.client.latency_ms

    async def synchronize(self, actor_id: int) -> int:
        owner(actor_id)
        bot = self.integration
        if not bot.storage_ready:
            raise BindingConflict("sync_unavailable")
        if bot.sync.lock.locked():
            raise BindingConflict("sync_busy")
        async with bot.sync.lock:
            return await bot.sync.full(actor_id=actor_id)

    async def pause(self, actor_id: int, paused: bool) -> None:
        owner(actor_id)
        bot = self.integration
        if not bot.storage_ready:
            raise BindingConflict("sync_unavailable")
        async with bot.sync.lock:
            owner(actor_id)
            await bot.store.record("sync_paused" if paused else "sync_resumed", paused=int(paused))
            bot.paused = paused
            availability.ready = False
            if not paused:
                bot.sync.connected = False
                bot.sync.recheck_at = 0

    async def dry_run(self, actor_id: int) -> Preview:
        owner(actor_id)
        async with self.integration.sync.lock:
            owner(actor_id)
            self._preview = None
            self._preview_result = None
            self._preview_error = None
            try:
                self._preview = await self.integration.migration.dry_run(actor_id)
            except PanelError as error:
                self._preview_error = error.code
                raise
            return self._preview

    def report(self, actor_id: int) -> str:
        owner(actor_id)
        if self._preview_error is not None:
            return f"RemnaWave · предварительная сверка\nПроверка прервана: {self._preview_error}."
        if self._preview is None or self._preview.actor_id != actor_id:
            raise BindingConflict("preview_expired")
        return render_report(self._preview, self._preview_result)

    async def apply(self, actor_id: int, nonce: str) -> dict[int, str]:
        owner(actor_id)
        async with self.integration.sync.lock:
            owner(actor_id)
            if self._preview is None or self._preview_result is not None:
                raise BindingConflict("preview_expired")
            self._preview_result = await self.integration.migration.apply(actor_id, self._preview, nonce)
            return self._preview_result

    async def read_page(self, actor_id: int, section: str, page: int) -> tuple[list[Any], bool]:
        owner(actor_id)
        start = page * 10
        if section == "journal":
            result = await self.integration.store.journal(start)
            owner(actor_id)
            return result, len(result) == 10
        if section == "unlinked":
            entries: list[Any] = sorted(self.integration.sync.unlinked.items())
            if not self.integration.enabled and self._preview and self._preview.actor_id == actor_id:
                entries = self._preview.panel_only
        elif section == "queue":
            entries = pending_requests(service_requests_snapshot(status=PENDING))
        elif section == "issues":
            entries = [
                (uid, meta.get("remnawave_id"), meta["remnawave_issue"])
                for uid, meta in authorized_users_snapshot(fields=("remnawave_id", "remnawave_issue")).items()
                if meta.get("remnawave_issue")
            ]
        else:
            raise BindingConflict("invalid_action")
        return entries[start : start + 10], len(entries) > start + 10

    async def retry(self, actor_id: int, request_id: int) -> None:
        owner(actor_id)
        async with self.integration.sync.lock:
            if not self.integration.storage_ready:
                raise BindingConflict("sync_unavailable")
            await self.integration.worker.retry(actor_id, request_id)

    async def _reserve_username(self, actor_id: int, uid: int, username: str) -> None:
        """Caller holds the lock shared by provisioning and synchronization."""
        client = self.integration.client
        validate_username(username)

        def reserve(config: UserData) -> None:
            owner(actor_id, config)
            local = config.authorized_users.get(str(uid))
            if not local or local.get("access_state") != "approved" or is_billing_exempt_meta(local):
                raise BindingConflict("local_missing")
            if previously_issued(local):
                raise BindingConflict("existing_subscription")
            pending = [row for row in pending_requests(config.service_requests) if row["user_id"] == uid]
            if any((row[OPERATION].get("plan") or {}).get("sent") for row in pending):
                raise BindingConflict("username_locked")
            if username_in_use(config.authorized_users, config.service_requests, uid, username):
                raise BindingConflict("username_taken")
            local[RESERVED_USERNAME] = username
            for row in pending:
                operation = dict(row[OPERATION])
                if operation["source"] != client.source:
                    continue
                operation["username"] = username
                operation.pop("plan", None)
                if operation.get("conflict") in {"username_required", "username_taken"}:
                    operation.pop("conflict")
                    operation.update(attempts=0, due=0)
                save_operation(config, int(row["id"]), operation)

        await check_panel_username(client, username)
        await update_user_data(reserve)

    def stage(self, actor_id: int, action: OwnerAction) -> str:
        owner(actor_id)
        if actor_id != action.actor_id:
            raise BindingConflict("invalid_action")
        nonce = secrets.token_hex(12)
        self._action = (nonce, time.monotonic() + 300, action)
        return nonce

    async def apply_action(self, actor_id: int, nonce: str) -> str:
        owner(actor_id)
        bot = self.integration
        async with bot.sync.lock:
            owner(actor_id)
            current = self._action
            if not current or current[0] != nonce or current[1] < time.monotonic() or current[2].actor_id != actor_id:
                raise BindingConflict("preview_expired")
            self._action = None
            action = current[2]
            if action.kind == "bind" and action.remote_id is not None:
                await bot.migration.bind(actor_id, action.value, action.remote_id, action.previous_id)
                bot.sync.unlinked.pop(action.remote_id, None)
                return "Связь подтверждена."
            if not bot.storage_ready:
                raise BindingConflict("sync_unavailable")
            if action.kind == "name" and action.username is not None:
                await self._reserve_username(actor_id, action.value, action.username)
                return "Имя аккаунта RemnaWave зарезервировано."
            if action.kind == "create" and action.end is not None:
                end = action.end
                key = await update_user_data(
                    lambda config: enqueue_manual(config, actor_id, action.value, end, bot.client.source)
                )
                await bot.store.record("owner_create_queued")
                return f"Создание аккаунта поставлено в очередь, операция #{key}."
            if action.kind == "accept":
                await bot.worker.accept_panel_state(actor_id, action.value)
                return "Доступ сверён с панелью. Операция завершена."
            raise BindingConflict("invalid_action")
