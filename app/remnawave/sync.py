"""Full and targeted reconciliation, with publication only after complete reads."""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from typing import Any

from ..persistence.remnawave import RemnaWaveStore
from ..runtime.logging import logger
from ..storage import UserData, authorized_users_snapshot, get_user_meta_copy, update_user_data
from ..subscriptions.requests.operations import owner_meta_from_config, queue_message
from .access import owner
from .account_state import availability, cache_of, managed, previously_issued, project, same_panel_account
from .client import MAX_CONNECTIONS, PanelClient, PanelError
from .models import PanelUser, short_id_from_url


async def _read_parallel(ids: Collection[int], read: Callable[[int], Awaitable[None]]) -> None:
    """Keep up to four reads busy, draining the in-flight work on the first failure."""
    pending = iter(ids)
    stopped = False

    async def consume() -> None:
        nonlocal stopped
        while not stopped and (remote_id := next(pending, None)) is not None:
            try:
                await read(remote_id)
            except BaseException:
                stopped = True
                raise

    workers = (consume() for _ in range(min(MAX_CONNECTIONS, len(ids))))
    for result in await asyncio.gather(*workers, return_exceptions=True):
        if isinstance(result, BaseException):
            raise result


def _bindings() -> dict[int, str]:
    users = authorized_users_snapshot(fields=("remnawave_id",))
    return {int(meta["remnawave_id"]): key for key, meta in users.items() if managed(meta)}


@dataclass(frozen=True)
class _WebhookRead:
    user: PanelUser | None
    previous_cache: dict[str, Any] | None = None
    issue: str | None = None
    count: int = 0


class Synchronizer:
    def __init__(self, client: PanelClient, store: RemnaWaveStore) -> None:
        self.client = client
        self.store = store
        self.lock = asyncio.Lock()
        self.unlinked: dict[int, str] = {}
        self.connected = False
        self.full_pending = False
        self.recheck_at = 0.0
        self.failures = 0
        self.errors = 0

    async def failed(self, error: PanelError) -> None:
        self.connected = False
        availability.ready = False
        self.failures += 1
        self.errors += 1
        self.recheck_at = time.monotonic() + max(error.delay, min(300, 10 * 2 ** min(self.failures - 1, 5)))
        logger.warning(
            "API request failed",
            extra={
                "action": "remnawave_api_failed",
                "result": error.code,
                "attempts": self.failures,
                "retry_sec": round(self.recheck_at - time.monotonic(), 1),
            },
        )
        await self.store.record(f"api_{error.code}", amount=self.failures)

    async def full(self, *, actor_id: int | None = None) -> int:
        """Caller holds the integration lock across API reads and SQLite publication."""
        if actor_id is not None:
            owner(actor_id)
        started = time.monotonic()
        await self.store.record("sync_started", last_attempt=int(time.time()))
        manual_or_initial = actor_id is not None or not self.connected
        log_start = logger.info if manual_or_initial else logger.debug
        log_start("Synchronization started", extra={"action": "remnawave_sync_started", "user_id": actor_id})
        linked = _bindings()
        try:
            inventory = {user.id: user for user in await self.client.list_users()}

            # A complete keyset scan is necessary but can race inserts, changes and
            # removals. A per-id, authenticated 404 confirms a missing account.
            async def resolve(user_id: int) -> None:
                user = await self.client.get_user(user_id)
                if user is not None:
                    inventory[user_id] = user

            await _read_parallel(linked.keys() - inventory.keys(), resolve)
            counts = await self._counts(linked.keys() & inventory.keys())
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
                    if linked.get(remote_id) != key:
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
        unlinked = {uid: user.username for uid, user in inventory.items() if uid not in published}
        log_end = logger.info if manual_or_initial or changes or self.unlinked != unlinked else logger.debug
        self.unlinked = unlinked
        duration = round((time.monotonic() - started) * 1000)
        await self.store.record(
            "sync_completed", amount=changes, last_success=int(time.time()), sync_duration_ms=duration
        )
        self.connected = True
        self.full_pending = False
        if self.failures:
            logger.info("API connection restored", extra={"action": "remnawave_recovered", "failed": self.failures})
        self.failures = 0
        self.recheck_at = 0
        availability.checked_at = time.monotonic()
        availability.global_hwid = (self.client.source, hwid_settings) if hwid_settings is not None else None
        log_end(
            "Synchronization completed",
            extra={
                "action": "remnawave_sync_completed",
                "duration_ms": duration,
                "result": "success",
                "changed": changes,
                "linked": len(published),
                "unlinked": len(self.unlinked),
            },
        )
        return changes

    async def _counts(self, user_ids: set[int]) -> dict[int, int]:
        counts: dict[int, int] = {}

        async def read(user_id: int) -> None:
            counts[user_id] = await self.client.count_devices(user_id)

        await _read_parallel(sorted(user_ids), read)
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

    async def _read_webhook(self, remote_id: int, uid: str | None) -> _WebhookRead | None:
        previous = get_user_meta_copy(int(uid)) if uid is not None else None
        if uid is not None and (not previous or previous.get("remnawave_id") != remote_id):
            return None
        user = await self.client.get_user(remote_id)
        if uid is None or previous is None:
            return _WebhookRead(user)
        duplicates: Counter[int] = Counter()
        if user is not None and user.telegram_id == int(uid):
            matches = await self.client.list_users(telegram_id=int(uid))
            if not matches or (len(matches) == 1 and matches[0].id != remote_id):
                # The account moved between the two REST reads. Retry with a fresh pair.
                return None
            duplicates[int(uid)] = len(matches)
        issue = self._linked_issue(int(uid), previous, user, duplicates)
        count = await self.client.count_devices(remote_id) if user is not None and not issue else 0
        return _WebhookRead(user, cache_of(previous), issue, count)

    async def webhook_batch(self) -> None:
        """Publish successful REST reads together, leaving failed or rebound IDs pending."""
        inbox = dict(await self.store.inbox())
        if not inbox:
            return
        linked = _bindings()
        results: dict[int, _WebhookRead] = {}

        async def read(remote_id: int) -> None:
            result = await self._read_webhook(remote_id, linked.get(remote_id))
            if result is not None:
                results[remote_id] = result

        try:
            await _read_parallel(inbox, read)
        except PanelError as error:
            await self.failed(error)
        if not results:
            return

        def publish(config: UserData) -> tuple[list[tuple[int, int]], int]:
            # Linked accounts only require point lookups. A previously unknown
            # remote ID can have been adopted by any profile during the REST reads.
            current = _bindings() if results.keys() - linked.keys() else {}
            processed = []
            issues = 0
            for remote_id, result in results.items():
                uid = linked.get(remote_id)
                if uid is not None:
                    meta = config.authorized_users.get(uid)
                    if not meta or meta.get("remnawave_id") != remote_id:
                        continue
                    if cache_of(meta) != result.previous_cache:
                        continue
                    if not result.issue and result.user is not None:
                        config.authorized_users[uid] = project(meta, result.user, result.count, self.client.source)
                    elif self._set_issue(config, uid, meta, result.issue):
                        issues += 1
                elif remote_id in current:
                    continue
                processed.append((remote_id, inbox[remote_id]))
            if issues:
                self._notify_discrepancies(config, issues)
            return processed, issues

        processed, issues = await update_user_data(publish)
        for remote_id, _ in processed:
            user = results[remote_id].user
            if remote_id in linked or user is None:
                self.unlinked.pop(remote_id, None)
            else:
                self.unlinked[remote_id] = user.username
        if issues:
            await self.store.record("webhook_discrepancy", amount=issues)
        await self.store.mark_webhooks_handled(processed)
