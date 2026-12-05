"""Full and targeted reconciliation, with publication only after complete reads."""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from typing import Any

from ..persistence.remnawave import RemnaWaveStore
from ..runtime.logging import logger
from ..storage import UserData, authorized_users_snapshot, update_user_data
from ..subscriptions.requests.operations import owner_meta_from_config, queue_message
from .access import owner
from .account_state import availability, cache_of, managed, previously_issued, project, same_panel_account
from .client import PanelClient, PanelError
from .models import PanelUser, short_id_from_url


class Synchronizer:
    def __init__(self, client: PanelClient, store: RemnaWaveStore) -> None:
        self.client = client
        self.store = store
        self.lock = asyncio.Lock()
        self.unlinked: dict[int, str] = {}
        self.connected = False
        self.recheck_at = 0.0
        self.failures = 0
        self.errors = 0

    async def failed(self, error: PanelError) -> None:
        self.connected = False
        availability.ready = False
        self.failures += 1
        self.errors += 1
        self.recheck_at = time.monotonic() + max(error.delay, min(300, 10 * 2 ** min(self.failures - 1, 5)))
        logger.warning("RemnaWave API: %s", error.code, extra={"action": "remnawave_api_failed"})
        await self.store.record(f"api_{error.code}", amount=self.failures)

    async def full(self, *, actor_id: int | None = None) -> int:
        """Caller holds the integration lock across API reads and SQLite publication."""
        if actor_id is not None:
            owner(actor_id)
        started = time.monotonic()
        await self.store.record("sync_started", last_attempt=int(time.time()))
        logger.info("RemnaWave synchronization started", extra={"action": "remnawave_sync_started"})
        local = authorized_users_snapshot()
        try:
            inventory = {user.id: user for user in await self.client.list_users()}
            linked = {int(meta["remnawave_id"]) for meta in local.values() if managed(meta)}
            # A complete keyset scan is necessary but can race inserts, changes and
            # removals. A per-id, authenticated 404 confirms a missing account.
            unresolved = linked - inventory.keys()
            for user_id in unresolved:
                user = await self.client.get_user(user_id)
                if user is not None:
                    inventory[user_id] = user
            counts = await self._counts(linked & inventory.keys())
        except PanelError as error:
            await self.failed(error)
            raise

        try:
            hwid_settings = await self.client.get_hwid_settings()
        except PanelError as error:
            logger.debug("RemnaWave global HWID settings unavailable: %s", error.code)
            hwid_settings = None

        duplicates = Counter(user.telegram_id for user in inventory.values() if user.telegram_id)
        short_ids = Counter(user.short_uuid for user in inventory.values())

        def publish(config: UserData) -> tuple[set[int], int]:
            if actor_id is not None:
                owner(actor_id, config)
            changes = 0
            disparities = 0
            for key, meta in config.authorized_users.items():
                if managed(meta):
                    remote_id = int(meta["remnawave_id"])
                    if remote_id not in linked:
                        continue
                    user = inventory.get(remote_id)
                    issue = self._linked_issue(int(key), meta, user, duplicates)
                    if not issue and user is not None:
                        updated = project(meta, user, counts[remote_id], self.client.source)
                        if updated != meta:
                            config.authorized_users[key] = updated
                            changes += 1
                        continue
                elif previously_issued(meta):
                    short_id = short_id_from_url(meta.get("connection_url"))
                    issue = "needs_link" if short_ids.get(short_id or "") else "local_only"
                else:
                    continue
                if self._set_issue(config, key, meta, issue):
                    changes += 1
                    disparities += 1
            if disparities:
                self._notify_discrepancies(config, disparities)
            return {int(meta["remnawave_id"]) for meta in config.authorized_users.values() if managed(meta)}, changes

        published, changes = await update_user_data(publish)
        self.unlinked = {uid: user.username for uid, user in inventory.items() if uid not in published}
        duration = round((time.monotonic() - started) * 1000)
        await self.store.record(
            "sync_completed", amount=changes, last_success=int(time.time()), sync_duration_ms=duration
        )
        self.connected = True
        self.failures = 0
        self.recheck_at = 0
        availability.checked_at = time.monotonic()
        availability.global_hwid = (self.client.source, hwid_settings) if hwid_settings is not None else None
        logger.info(
            "RemnaWave synchronization completed: %s changed, %s linked, %s unlinked",
            changes,
            len(published),
            len(self.unlinked),
            extra={"action": "remnawave_sync_completed", "duration_ms": duration},
        )
        return changes

    async def _counts(self, user_ids: set[int]) -> dict[int, int]:
        ids = sorted(user_ids)
        counts = {}
        for start in range(0, len(ids), 4):
            batch = ids[start : start + 4]
            values = await asyncio.gather(
                *(self.client.count_devices(user_id) for user_id in batch), return_exceptions=True
            )
            for user_id, value in zip(batch, values, strict=True):
                if isinstance(value, BaseException):
                    raise value
                counts[user_id] = value
        return counts

    def _linked_issue(
        self, uid: int, meta: dict[str, Any], user: PanelUser | None, duplicates: Counter[int]
    ) -> str | None:
        if cache_of(meta).get("source") != self.client.source:
            return "different_panel"
        if user is None:
            return "deleted"
        if not same_panel_account(meta, user, self.client.source):
            return "identity_changed"
        if user.telegram_id != uid or duplicates[uid] > 1:
            return "telegram_conflict"
        return None

    @staticmethod
    def _set_issue(config: UserData, key: str, meta: dict[str, Any], issue: str | None) -> bool:
        if issue is None or meta.get("remnawave_issue") == issue:
            return False
        config.authorized_users[key] = {**meta, "remnawave_issue": issue}
        return True

    @staticmethod
    def _notify_discrepancies(config: UserData, count: int) -> None:
        actor = owner_meta_from_config(config)
        if actor and actor.get("enabled"):
            queue_message(
                config,
                recipient_ids=[int(actor["user_id"])],
                kind="remnawave_discrepancy",
                text=f"RemnaWave · новых или изменившихся расхождений: {count}.",
                parse_mode=None,
                reply_markup=[[{"text": "Расхождения", "callback_data": "rw:issues:0"}]],
            )

    async def refresh_user(self, remote_id: int) -> None:
        """A webhook supplies only the numeric id. All values come from REST."""
        local = {
            uid: meta for uid, meta in authorized_users_snapshot().items() if meta.get("remnawave_id") == remote_id
        }
        user = await self.client.get_user(remote_id)
        if not local:
            if user is None:
                self.unlinked.pop(remote_id, None)
            else:
                self.unlinked[remote_id] = user.username
            return
        self.unlinked.pop(remote_id, None)
        uid, previous = next(iter(local.items()))
        duplicates: Counter[int] = Counter()
        if user is not None and user.telegram_id == int(uid):
            duplicates[int(uid)] = len(await self.client.list_users(telegram_id=int(uid)))
        issue = self._linked_issue(int(uid), previous, user, duplicates)
        count = await self.client.count_devices(remote_id) if user is not None and not issue else 0

        def publish(config: UserData) -> bool:
            meta = config.authorized_users.get(uid)
            if not meta or meta.get("remnawave_id") != remote_id:
                return False
            if not issue and user is not None:
                config.authorized_users[uid] = project(meta, user, count, self.client.source)
                return False
            changed = self._set_issue(config, uid, meta, issue)
            if changed:
                self._notify_discrepancies(config, 1)
            return changed

        if await update_user_data(publish):
            await self.store.record("webhook_discrepancy")

    async def webhook_batch(self) -> None:
        for remote_id, last_row in await self.store.inbox():
            try:
                await self.refresh_user(remote_id)
            except PanelError as error:
                await self.failed(error)
                return
            await self.store.mark_webhooks_handled(remote_id, last_row)

    def ready_to_probe(self) -> bool:
        return not self.connected and time.monotonic() >= self.recheck_at
