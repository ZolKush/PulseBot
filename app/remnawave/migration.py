"""Owner-confirmed adoption of existing subscriptions by the short id in their saved URLs."""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ..persistence.remnawave import RemnaWaveStore
from ..storage import (
    UserData,
    authorized_users_snapshot,
    get_user_meta_copy,
    service_requests_snapshot,
    update_user_data,
)
from ..subscriptions.requests.state import ACTIVATION_PENDING, parse_datetime
from .access import owner
from .account_state import cache_of, local_binding_version, previously_issued, project, same_panel_account
from .client import PanelClient, PanelError
from .models import PanelUser, short_id_from_url, utc_iso

PREVIEW_LIFETIME = 15 * 60


class BindingConflict(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _remote_version(user: PanelUser) -> tuple[object, ...]:
    return (
        user.id,
        user.username,
        user.short_uuid,
        user.subscription_url,
        utc_iso(user.created_at),
        utc_iso(user.updated_at),
        utc_iso(user.expires_at),
        user.telegram_id,
        user.status,
        user.traffic_limit,
        user.traffic_strategy,
        user.hwid_limit,
    )


def _write_in_flight(requests: Mapping[str, dict[str, Any]], uid: int) -> bool:
    return any(
        row.get("user_id") == uid
        and row.get("status") == ACTIVATION_PENDING
        and (row.get("remnawave_operation", {}).get("plan") or {}).get("sent")
        for row in requests.values()
    )


@dataclass(frozen=True)
class Match:
    uid: int
    status: str
    remote: PanelUser | None = field(default=None, repr=False)
    local_version: tuple[object, ...] = field(default=(), repr=False)
    findings: tuple[str, ...] = ()


@dataclass(frozen=True)
class Preview:
    rows: list[Match]
    panel_only: list[tuple[int, str]]
    panel_duplicates: dict[str, int]
    panel_count: int
    fingerprint: str = field(repr=False)
    actor_id: int = 0
    nonce: str = field(default_factory=lambda: secrets.token_hex(12), repr=False)
    valid_until: float = field(default_factory=lambda: time.monotonic() + PREVIEW_LIFETIME)


_STATUS = {
    "link": "привязать",
    "linked": "связь уже установлена",
    "invalid_link": "нет извлекаемого shortUuid",
    "local_only": "только ZeroNet",
    "ambiguous": "неоднозначный shortUuid / дубликат ссылки",
    "telegram_conflict": "конфликт Telegram ID или дубликат в панели",
    "binding_conflict": "конфликт постоянной связи",
}


def make_preview(local: dict[str, dict[str, Any]], panel: list[PanelUser], *, source: str, actor_id: int) -> Preview:
    issued = {uid: meta for uid, meta in local.items() if previously_issued(meta)}
    by_id = {user.id: user for user in panel}
    by_short: dict[str, list[PanelUser]] = defaultdict(list)
    telegrams = Counter(user.telegram_id for user in panel if user.telegram_id)
    for user in panel:
        by_short[user.short_uuid].append(user)
    links: dict[int, list[str]] = defaultdict(list)
    for uid, meta in issued.items():
        if meta.get("remnawave_id"):
            links[int(meta["remnawave_id"])].append(uid)
    tokens = {uid: short_id_from_url(meta.get("connection_url")) for uid, meta in issued.items()}
    token_counts = Counter(tokens.values())
    matched_ids: set[int] = set()
    rows = []
    for uid, meta in sorted(issued.items(), key=lambda item: int(item[0])):
        token = tokens[uid]
        remote_id: int = int(meta.get("remnawave_id") or 0)
        candidates = by_short.get(token or "", [])
        matched_ids.update(user.id for user in candidates)
        if remote_id in by_id:
            matched_ids.add(remote_id)
        existing = by_id.get(remote_id)
        remote = existing if remote_id else (candidates[0] if len(candidates) == 1 else None)
        if remote_id and (
            existing is None or not same_panel_account(meta, existing, source) or links[remote_id] != [uid]
        ):
            status = "binding_conflict"
        elif not remote_id and token is None:
            status = "invalid_link"
        elif not remote_id and (len(candidates) > 1 or token_counts[token] > 1):
            status = "ambiguous"
        elif remote is None:
            status = "local_only"
        elif links.get(remote.id) and links[remote.id] != [uid]:
            status = "binding_conflict"
        elif (remote.telegram_id is not None and remote.telegram_id != int(uid)) or telegrams[int(uid)] > (
            1 if remote.telegram_id == int(uid) else 0
        ):
            status = "telegram_conflict"
        else:
            status = "linked" if remote_id and remote.telegram_id == int(uid) else "link"
        findings = []
        if remote is not None:
            local_name = meta.get("subscription_name") or meta.get("nickname") or "не задано"
            if local_name != remote.username:
                # Imported display names are arbitrary text. Only the API account name enters the report.
                findings.append(f"имя отличается → {remote.username}")
            if parse_datetime(meta.get("subscription_end_at")) != remote.expires_at:
                previous = parse_datetime(meta.get("subscription_end_at"))
                findings.append(
                    f"срок отличается · {utc_iso(previous) if previous else 'нет'} → {utc_iso(remote.expires_at)}"
                )
            if remote.telegram_id is None:
                findings.append("Telegram ID отсутствует")
            elif remote.telegram_id != int(uid):
                findings.append("Telegram ID отличается")
        rows.append(Match(int(uid), status, remote, local_binding_version(meta), tuple(findings)))
    duplicates = {
        "shortUuid": sum(count > 1 for count in (*token_counts.values(), *(len(group) for group in by_short.values())))
        - int(token_counts[None] > 1),
        "Telegram ID": sum(count > 1 for count in telegrams.values()),
        "связь": sum(len(ids) > 1 for ids in links.values()),
    }
    fingerprint = hashlib.sha256(
        json.dumps(
            [source, [(row.uid, row.status, row.local_version) for row in rows], sorted(map(_remote_version, panel))],
            ensure_ascii=False,
        ).encode()
    ).hexdigest()
    return Preview(
        rows,
        [(user.id, user.username) for user in panel if user.id not in matched_ids],
        duplicates,
        len(panel),
        fingerprint,
        actor_id,
    )


def render_report(preview: Preview, applied: dict[int, str] | None = None) -> str:
    counts = Counter(row.status for row in preview.rows)
    lines = [
        "RemnaWave · предварительная сверка" if applied is None else "RemnaWave · результат применения",
        f"Подписок ZeroNet проверено: {len(preview.rows)}. Аккаунтов панели: {preview.panel_count}.",
        f"Однозначные соответствия: {counts['link'] + counts['linked']}. Только RemnaWave: {len(preview.panel_only)}.",
        "Дубликаты: " + ", ".join(f"{key} — {value}" for key, value in preview.panel_duplicates.items()),
        *(f"{label}: {counts[key]}" for key, label in _STATUS.items()),
        f"Ошибки извлечения идентификатора: {counts['invalid_link']}.",
        "",
    ]
    for row in preview.rows:
        remote = f" → #{row.remote.id}" if row.remote else ""
        result = (
            applied.get(row.uid, "не применено в этом запуске")
            if applied is not None and row.status == "link"
            else None
        )
        details = "; ".join(row.findings)
        action = "записать связь и параметры, сохранить ссылку" if row.status == "link" else "оставить без изменений"
        if row.status == "link" and row.remote and row.remote.telegram_id is None:
            action += ", заполнить Telegram ID"
        lines.append(
            f"ZeroNet #{row.uid}{remote} · {_STATUS[row.status]} · {action}"
            + (f" · {details}" if details else "")
            + (f" · {result}" if result else "")
        )
    if preview.panel_only:
        lines.extend(["", "Только RemnaWave · данные остаются без изменений"])
        lines.extend(f"#{uid} · {name}" for uid, name in preview.panel_only)
    return "\n".join(lines)


class Migration:
    def __init__(self, client: PanelClient, store: RemnaWaveStore) -> None:
        self.client = client
        self.store = store

    async def dry_run(self, actor_id: int) -> Preview:
        owner(actor_id)
        panel = await self.client.list_users()
        owner(actor_id)
        return make_preview(authorized_users_snapshot(), panel, source=self.client.source, actor_id=actor_id)

    async def apply(self, actor_id: int, preview: Preview, nonce: str) -> dict[int, str]:
        owner(actor_id)
        if actor_id != preview.actor_id or nonce != preview.nonce or time.monotonic() > preview.valid_until:
            raise BindingConflict("preview_expired")
        refreshed = await self.dry_run(actor_id)
        if refreshed.fingerprint != preview.fingerprint:
            raise BindingConflict("preview_changed")
        candidates = [(row, row.remote) for row in refreshed.rows if row.status == "link" and row.remote is not None]
        if not candidates:
            return {}
        owner(actor_id)
        await self.store.backup()
        await self.store.install(backup=False)
        outcomes = {}
        for row, remote in candidates:
            try:
                await self._bind(actor_id, row.uid, remote.id, row.local_version, expected=remote)
            except BindingConflict as error:
                outcomes[row.uid] = error.code
            except PanelError as error:
                outcomes[row.uid] = f"api_{error.code}"
                # Keep successful rows durable. A fresh preview can resume from
                # the first incomplete row, including a lost PATCH response.
                break
            else:
                outcomes[row.uid] = "связь подтверждена"
        await self.store.record(
            "migration_applied", amount=sum(value == "связь подтверждена" for value in outcomes.values())
        )
        return outcomes

    async def bind(self, actor_id: int, uid: int, remote_id: int, previous_id: int | None) -> None:
        owner(actor_id)
        local = get_user_meta_copy(uid)
        if local is None:
            raise BindingConflict("local_missing")
        stored_id = local.get("remnawave_id")
        if stored_id not in {None, remote_id} and stored_id != previous_id:
            raise BindingConflict("binding_conflict")
        if previous_id is not None and stored_id != previous_id:
            raise BindingConflict("binding_conflict")
        deleted_rebind = False
        if (
            previous_id is not None
            and previous_id != remote_id
            and _write_in_flight(service_requests_snapshot(user_id=uid, status=ACTIVATION_PENDING), uid)
        ):
            if (
                cache_of(local).get("source") != self.client.source
                or await self.client.get_user(previous_id) is not None
            ):
                raise BindingConflict("payment_in_flight")
            deleted_rebind = True
        await self.store.install()
        await self._bind(actor_id, uid, remote_id, local_binding_version(local), deleted_rebind=deleted_rebind)

    async def _bind(
        self,
        actor_id: int,
        uid: int,
        remote_id: int,
        version: tuple[object, ...],
        *,
        expected: PanelUser | None = None,
        deleted_rebind: bool = False,
    ) -> None:
        owner(actor_id)
        local = get_user_meta_copy(uid)
        if local is None or local_binding_version(local) != version:
            raise BindingConflict("local_changed")
        if (
            not deleted_rebind
            and local.get("remnawave_id") != remote_id
            and _write_in_flight(service_requests_snapshot(user_id=uid, status=ACTIVATION_PENDING), uid)
        ):
            raise BindingConflict("payment_in_flight")
        others = authorized_users_snapshot(remote_id=remote_id)
        if any(int(other) != uid and meta.get("remnawave_id") == remote_id for other, meta in others.items()):
            raise BindingConflict("binding_conflict")
        existing = await self.client.list_users(telegram_id=uid)
        user = await self.client.get_user(remote_id)
        if user is None:
            raise BindingConflict("panel_user_missing")
        if expected is not None and _remote_version(expected) != _remote_version(user):
            raise BindingConflict("panel_changed")
        if user.telegram_id not in (None, uid) or any(candidate.id != remote_id for candidate in existing):
            raise BindingConflict("telegram_conflict")
        if user.telegram_id is None:
            owner(actor_id)
            # The panel has no conditional update. Only this verified blank field
            # is supplied and the next read confirms the association.
            await self.client.patch_telegram(remote_id, uid)
            user = await self.client.get_user(remote_id)
        if user is None or user.telegram_id != uid:
            raise BindingConflict("telegram_conflict")
        if expected is not None and (
            user.short_uuid != expected.short_uuid or user.subscription_url != expected.subscription_url
        ):
            raise BindingConflict("panel_changed")
        count = await self.client.count_devices(user.id)
        confirmed = user

        def finish(config: UserData) -> None:
            owner(actor_id, config)
            current = config.authorized_users.get(str(uid))
            if current is None or local_binding_version(current) != version:
                raise BindingConflict("local_changed")
            if any(
                key != str(uid) and meta.get("remnawave_id") == remote_id
                for key, meta in config.authorized_users.items()
            ):
                raise BindingConflict("binding_conflict")
            if (
                not deleted_rebind
                and current.get("remnawave_id") != remote_id
                and _write_in_flight(config.service_requests, uid)
            ):
                raise BindingConflict("payment_in_flight")
            config.authorized_users[str(uid)] = project(
                current, confirmed, count, self.client.source, keep_link=expected is not None
            )

        await update_user_data(finish)
        await self.store.record("account_bound")
