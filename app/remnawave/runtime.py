"""Own the lifetime of the shared client, scheduled work and webhook listener."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from telegram.ext import ContextTypes

from ..config import DATA_DIR, SECRETS, SETTINGS
from ..messaging.review_sync import sync_service_review_messages
from ..persistence.remnawave import RemnaWaveStore
from ..runtime.logging import logger
from ..storage import service_requests_snapshot
from .account_state import availability
from .client import PanelClient, PanelError
from .migration import Migration
from .queue import OPERATION, PENDING, pending_requests
from .sync import Synchronizer
from .webhooks import WebhookServer
from .worker import OperationWorker


class Integration:
    def __init__(
        self, client: PanelClient, store: RemnaWaveStore, *, enabled: bool, webhook_secret: str | None = None
    ) -> None:
        self.client = client
        self.store = store
        self.enabled = enabled
        self.storage_ready = False
        self.paused = False
        self.sync = Synchronizer(client, store)
        self.migration = Migration(client, store)
        self.worker = OperationWorker(self.sync, SETTINGS.REMNAWAVE_TEMPLATE)
        self.webhook = WebhookServer(store, webhook_secret) if webhook_secret else None
        self.webhook_listening = False
        self._closed = False

    async def start(self) -> None:
        availability.ready = False
        availability.global_hwid = None
        if not self.enabled:
            return
        try:
            await self.store.install()
            control = await self.store.read_control()
        except Exception as error:
            logger.error(
                "RemnaWave SQLite initialization failed (%s)",
                type(error).__name__,
                extra={"action": "remnawave_storage_failed"},
            )
            return
        self.storage_ready = True
        self.paused = bool(control.get("paused"))
        logger.info("Integration ready", extra={"mode": "paused" if self.paused else "active"})
        if self.webhook:
            try:
                await self.webhook.start(SETTINGS.REMNAWAVE_WEBHOOK_BIND_HOST, SETTINGS.REMNAWAVE_WEBHOOK_PORT)
            except OSError:
                logger.error("RemnaWave webhook listener could not start", extra={"action": "remnawave_webhook_failed"})
                await self.store.record("webhook_listener_failed")
            else:
                self.webhook_listening = True
                logger.info("Webhook listener started")

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        availability.ready = False
        availability.global_hwid = None
        try:
            if self.webhook:
                await self.webhook.close()
        finally:
            self.webhook_listening = False
            await self.client.close()

    async def sync_job(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.storage_ready:
            return
        # A long payment or webhook batch can straddle the scheduled tick.
        # The next free queue tick retries it unless a full sync already succeeded.
        self.sync.full_pending = True
        if self.sync.lock.locked():
            logger.debug("Synchronization deferred, worker busy")
            return
        async with self.sync.lock:
            if self.paused or time.monotonic() < self.sync.recheck_at:
                logger.debug("Synchronization deferred", extra={"result": "paused" if self.paused else "backoff"})
                await self.store.prune()
                return
            try:
                await self.sync.full()
            except PanelError:
                return

    async def queue_job(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.storage_ready or self.paused or self.sync.lock.locked():
            return
        async with self.sync.lock:
            if not self.sync.connected or self.sync.full_pending:
                if time.monotonic() < self.sync.recheck_at:
                    return
                try:
                    await self.sync.full()
                except PanelError:
                    return
            completed = await self.worker.process()
            if self.sync.connected and self.webhook_listening:
                await self.sync.webhook_batch()
            if self.sync.connected and not availability.ready:
                availability.ready = not _ready_requests()
        if completed:
            logger.info("Payment operations processed", extra={"processed": len(completed)})
        for request_id in completed:
            try:
                await asyncio.wait_for(sync_service_review_messages(context.bot, request_id), timeout=12)
            except Exception:
                logger.warning(
                    "Could not synchronize RemnaWave payment cards", extra={"action": "remnawave_review_failed"}
                )


def _ready_requests() -> bool:
    seen = set()
    now = time.time()
    for row in pending_requests(service_requests_snapshot(status=PENDING)):
        if row["user_id"] in seen:
            continue
        seen.add(row["user_id"])
        operation = row[OPERATION]
        if not operation.get("conflict") and operation["due"] <= now:
            return True
    return False


def configured_integration() -> Integration | None:
    if not SETTINGS.REMNAWAVE_BASE_URL:
        return None
    return Integration(
        PanelClient(
            SETTINGS.REMNAWAVE_BASE_URL, SECRETS.REMNAWAVE_API_TOKEN, timeout=SETTINGS.REMNAWAVE_REQUEST_TIMEOUT
        ),
        RemnaWaveStore(Path(DATA_DIR)),
        enabled=SETTINGS.REMNAWAVE_ENABLED,
        webhook_secret=SECRETS.REMNAWAVE_WEBHOOK_SECRET if SETTINGS.REMNAWAVE_WEBHOOK_ENABLED else None,
    )
