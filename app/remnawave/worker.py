"""Reconcile and execute a payment or owner-initiated provisioning intent."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from ..config import TZ
from ..config.remnawave import RemnaWaveTemplate
from ..storage import (
    UserData,
    authorized_users_snapshot,
    get_service_request_copy,
    get_user_meta_copy,
    service_requests_snapshot,
    update_user_data,
)
from ..subscriptions.policy import PLAN_MONTHS, add_calendar_months
from ..subscriptions.requests import state
from ..subscriptions.requests.operations import activate_confirmed_payment, owner_meta_from_config, queue_message
from ..users.staff import is_billing_exempt_meta
from .access import owner
from .account_state import RESERVED_USERNAME, managed, previously_issued, project, same_panel_account
from .client import PanelError
from .migration import BindingConflict
from .models import CreateUser, PanelUser, utc_iso
from .queue import MANUAL, MAX_ATTEMPTS, OPERATION, PENDING, pending_requests, save_operation, username_in_use
from .sync import Synchronizer
from .usernames import check_panel_username, validate_username


def _when(user: PanelUser | None, now: datetime, request: dict[str, Any], operation: dict[str, Any]) -> datetime:
    if operation["fixed_end"] is not None:
        target = state.parse_datetime(operation["fixed_end"])
        if target is None or target <= now:
            raise BindingConflict("fixed_end_past")
        if user and target <= user.expires_at:
            raise BindingConflict("fixed_end_not_extension")
        return target
    months = request.get("period_months", PLAN_MONTHS)
    if type(months) is not int or not 1 <= months <= 36:
        raise BindingConflict("invalid_period")
    base = max(user.expires_at, now) if user else now
    return add_calendar_months(base.astimezone(TZ), months)


def _version(user: PanelUser | None) -> list[object] | None:
    if user is None:
        return None
    return [
        user.id,
        utc_iso(user.created_at),
        utc_iso(user.updated_at),
        utc_iso(user.expires_at),
        user.status,
        user.short_uuid,
    ]


class OperationWorker:
    def __init__(self, sync: Synchronizer, template: RemnaWaveTemplate | None) -> None:
        self.sync = sync
        self.client = sync.client
        self.store = sync.store
        self.template = template

    async def process(self) -> list[int]:
        """Caller holds the integration lock. The oldest intent blocks later intents per user."""
        completed: list[int] = []
        seen = set()
        attempted = 0
        for request in pending_requests(service_requests_snapshot(status=PENDING)):
            uid = request["user_id"]
            if uid in seen:
                continue
            seen.add(uid)
            operation = request[OPERATION]
            if operation.get("conflict") or operation["due"] > time.time():
                continue
            attempted += 1
            request_id = int(request["id"])
            try:
                await self._execute(request, operation)
            except BindingConflict as error:
                await self._hold(request_id, operation, error.code)
            except PanelError as error:
                if error.code == "username_taken":
                    await self._hold(request_id, operation, error.code)
                elif error.code == "rejected":
                    await self._hold(request_id, operation, "api_rejected")
                elif not error.temporary:
                    await self._hold(request_id, operation, f"api_{error.code}")
                    await self.sync.failed(error)
                    break
                else:
                    await self._retry_later(request_id, operation, error)
                    await self.sync.failed(error)
                    break
            else:
                completed.append(request_id)
            if attempted >= 8:
                break
        return completed

    async def _execute(self, request: dict[str, Any], operation: dict[str, Any]) -> None:
        uid, request_id = int(request["user_id"]), int(request["id"])
        local = self._local(uid, operation)
        plan = operation.get("plan")
        user = await self._find_remote(uid, local, operation)
        now = datetime.now(timezone.utc)
        starts_now = operation["fixed_end"] is None and (user is None or user.expires_at <= now)
        if plan is not None and not plan["sent"] and starts_now:
            plan = None
        if plan is not None:
            target = state.parse_datetime(plan["target"])
            if target is None:
                raise BindingConflict("invalid_operation")
            if user is not None and self._applied(uid, user, plan, username=operation["username"]):
                await self._publish(request, local, user)
                return
            if user is not None and user.status in {"DISABLED", "LIMITED"}:
                raise BindingConflict(user.status.lower())
            if _version(user) != plan["base"]:
                raise BindingConflict("panel_changed")
            if target <= now or (starts_now and plan["sent"]):
                raise BindingConflict("activation_time_uncertain")
        else:
            if user is not None and user.status in {"DISABLED", "LIMITED"}:
                raise BindingConflict(user.status.lower())
            target = _when(user, now, request, operation)
            plan = {
                "target": utc_iso(target),
                "base": _version(user),
                "sent": False,
            }
            operation["plan"] = plan
            await update_user_data(lambda config: save_operation(config, request_id, operation))

        has_ambiguous_write = plan["sent"]
        mutation_started = mutation_returned = False
        try:
            if user is not None:
                fresh = await self.client.get_user(user.id)
                if _version(fresh) != plan["base"] or fresh is None or fresh.telegram_id != uid:
                    raise BindingConflict("panel_changed")
                self._local(uid, operation, expected_id=user.id)
            else:
                existing = await self.client.list_users(telegram_id=uid)
                if existing:
                    raise BindingConflict("existing_panel_account")
                if previously_issued(self._local(uid, operation)):
                    raise BindingConflict("local_changed")
                username = operation["username"]
                if not has_ambiguous_write:
                    validate_username(username)
                    if username_in_use(
                        authorized_users_snapshot(fields=("remnawave_reserved_username", "subscription_name")),
                        service_requests_snapshot(status=PENDING),
                        uid,
                        username,
                    ):
                        raise BindingConflict("username_taken")
                body = self._creation(username, uid, target)
                await check_panel_username(self.client, username)

            # A timeout or crash after this commit may hide a successful write.
            # Retries reconcile the same identity and target before any mutation.
            plan["sent"] = True
            await update_user_data(lambda config: save_operation(config, request_id, operation))
            mutation_started = True
            if user is not None:
                await self.client.patch_expiry(user.id, target)
                mutation_returned = True
                confirmed = await self.client.get_user(user.id)
            else:
                created = await self.client.create(body)
                mutation_returned = True
                if created.username != username or created.telegram_id != uid:
                    raise BindingConflict("panel_changed")
                confirmed = await self.client.get_user(created.id)
        except PanelError as error:
            if not has_ambiguous_write and (not mutation_started or (error.unsent and not mutation_returned)):
                operation.pop("plan", None)
            raise
        except BindingConflict:
            if not has_ambiguous_write and not mutation_started:
                operation.pop("plan", None)
            raise
        if confirmed is None or not self._applied(uid, confirmed, plan, username=operation["username"]):
            raise BindingConflict("panel_changed")
        await self._publish(request, local, confirmed)

    def _local(self, uid: int, operation: dict[str, Any], *, expected_id: int | None = None) -> dict[str, Any]:
        local = get_user_meta_copy(uid)
        if local is None or is_billing_exempt_meta(local):
            raise BindingConflict("local_missing")
        if operation["source"] != self.client.source:
            raise BindingConflict("different_panel")
        if expected_id is not None and local.get("remnawave_id") != expected_id:
            raise BindingConflict("binding_conflict")
        return local

    async def _find_remote(self, uid: int, local: dict[str, Any], operation: dict[str, Any]) -> PanelUser | None:
        matches = await self.client.list_users(telegram_id=uid)
        if len(matches) > 1:
            raise BindingConflict("telegram_conflict")
        if managed(local):
            panel_user = await self.client.get_user(int(local["remnawave_id"]))
            if panel_user is None:
                raise BindingConflict("deleted")
            if not same_panel_account(local, panel_user, self.client.source):
                raise BindingConflict("binding_conflict")
            if panel_user.telegram_id != uid or not matches or matches[0].id != panel_user.id:
                raise BindingConflict("telegram_conflict")
            return panel_user
        if previously_issued(local):
            raise BindingConflict("needs_link")
        plan = operation.get("plan")
        if plan and plan["base"] is not None:
            raise BindingConflict("binding_conflict")
        username = operation.get("username")
        sent = bool(plan and plan["sent"])
        if not username or (not sent and username != local.get(RESERVED_USERNAME)):
            if matches:
                raise BindingConflict("existing_panel_account")
            raise BindingConflict("username_required")
        named = await self.client.by_username(username)
        if named is not None:
            if not matches or matches[0].id != named.id:
                raise BindingConflict("username_taken" if not matches else "existing_panel_account")
            if not sent or named.telegram_id != uid:
                raise BindingConflict("existing_panel_account")
            if authorized_users_snapshot(remote_id=named.id):
                raise BindingConflict("binding_conflict")
            return named
        if matches:
            raise BindingConflict("existing_panel_account")
        return None

    @staticmethod
    def _applied(uid: int, user: PanelUser, plan: dict[str, Any], *, username: str | None) -> bool:
        identity = (
            ([user.id, utc_iso(user.created_at)] == plan["base"][:2]) if plan["base"] else user.username == username
        )
        return bool(
            identity
            and plan["sent"]
            and user.telegram_id == uid
            and user.status == "ACTIVE"
            and utc_iso(user.expires_at) == plan["target"]
            and user.expires_at > datetime.now(timezone.utc)
        )

    def _creation(self, username: str, uid: int, target: datetime) -> CreateUser:
        template = self.template
        if template is None:
            raise BindingConflict("template_missing")
        body: CreateUser = {
            "username": username,
            "telegramId": uid,
            "expireAt": utc_iso(target),
            "trafficLimitBytes": template.traffic_limit_bytes,
            "trafficLimitStrategy": template.traffic_limit_strategy,
            "activeInternalSquads": [str(UUID(value)) for value in template.internal_squads],
            "externalSquadUuid": str(UUID(template.external_squad)) if template.external_squad else None,
        }
        if template.hwid_device_limit is not None:
            body["hwidDeviceLimit"] = template.hwid_device_limit
        return body

    async def _publish(
        self, request: dict[str, Any], old: dict[str, Any], user: PanelUser, *, actor_id: int | None = None
    ) -> None:
        uid, request_id = str(request["user_id"]), str(request["id"])
        count = await self.client.count_devices(user.id)
        created = not managed(old)
        manual = request["kind"] == MANUAL

        def finish(config: UserData) -> None:
            if actor_id is not None:
                owner(actor_id, config)
            row = config.service_requests.get(request_id)
            current = config.authorized_users.get(uid)
            if not row or row.get("status") != PENDING:
                raise BindingConflict("operation_missing")
            if not current or current.get("remnawave_id") != old.get("remnawave_id") or is_billing_exempt_meta(current):
                raise BindingConflict("local_changed")
            if any(key != uid and meta.get("remnawave_id") == user.id for key, meta in config.authorized_users.items()):
                raise BindingConflict("binding_conflict")
            if created and previously_issued(current):
                raise BindingConflict("local_changed")
            config.authorized_users[uid] = project(current, user, count, self.client.source)
            if manual:
                finished = {**row, "status": "approved", "updated_at": state.now_iso()}
                finished.pop(OPERATION, None)
                config.service_requests[request_id] = finished
            else:
                config.authorized_users[uid]["remnawave_cache"].pop("deadline_seen_at", None)
                activate_confirmed_payment(config, row, user.expires_at, send_link=created)

        await update_user_data(finish)
        self.sync.unlinked.pop(user.id, None)
        await self.store.record("account_created" if created else "operation_completed")

    async def _hold(self, request_id: int, operation: dict[str, Any], code: str) -> None:
        operation["conflict"] = code

        def publish(config: UserData) -> None:
            save_operation(config, request_id, operation)
            responsible = owner_meta_from_config(config)
            if responsible and responsible.get("enabled"):
                queue_message(
                    config,
                    recipient_ids=[int(responsible["user_id"])],
                    kind="remnawave_operation_conflict",
                    text=f"RemnaWave · операция #{request_id} требует проверки владельца.",
                    parse_mode=None,
                    reply_markup=[[{"text": "Очередь операций", "callback_data": "rw:queue:0"}]],
                )

        await update_user_data(publish)
        await self.store.record(f"operation_{code}")

    async def _retry_later(self, request_id: int, operation: dict[str, Any], error: PanelError) -> None:
        attempts = operation["attempts"] + 1
        operation.update(attempts=attempts, due=time.time() + max(error.delay, min(3600, 15 * 2 ** (attempts - 1))))
        if attempts >= MAX_ATTEMPTS:
            await self._hold(request_id, operation, "retry_limit")
        else:
            await update_user_data(lambda config: save_operation(config, request_id, operation))

    async def retry(self, actor_id: int, request_id: int) -> None:
        def requeue(config: UserData) -> None:
            owner(actor_id, config)
            request = config.service_requests.get(str(request_id))
            if request is None or request.get("status") != PENDING:
                raise BindingConflict("operation_missing")
            operation = {**request[OPERATION], "attempts": 0, "due": 0}
            operation.pop("conflict", None)
            save_operation(config, request_id, operation)

        owner(actor_id)
        await update_user_data(requeue)
        await self.store.record("owner_retry")

    async def accept_panel_state(self, actor_id: int, request_id: int) -> None:
        owner(actor_id)
        request = get_service_request_copy(request_id)
        if not request or request.get("status") != PENDING or not request[OPERATION].get("conflict"):
            raise BindingConflict("operation_missing")
        uid = int(request["user_id"])
        if (
            next(
                row["id"]
                for row in pending_requests(service_requests_snapshot(status=PENDING))
                if row["user_id"] == uid
            )
            != request_id
        ):
            raise BindingConflict("earlier_operation_pending")
        operation = request[OPERATION]
        local = self._local(uid, operation)
        user = await self._find_remote(uid, local, operation)
        if user is None or user.status != "ACTIVE" or user.expires_at <= datetime.now(timezone.utc):
            raise BindingConflict("activation_unconfirmed")
        await self._publish(request, local, user, actor_id=actor_id)
        await self.store.record("owner_accepted_panel_state")
