"""Telegram control of published incidents. Only the explicit preview confirmation publishes."""

from __future__ import annotations

import re
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from ..bot.guards import checked_staff, get_user_id, require_admin
from ..bot.ui import btn_back
from ..config import ZABBIX_API_TOKEN, ZABBIX_API_URL, logger
from ..messaging.incident_delivery import endpoint_key, incident_delivery_lock
from ..messaging.message_cleanup import record_navigation_result
from ..storage import (
    ImportantData,
    get_incident_copy,
    get_user_meta_copy,
    update_important_data,
    zabbix_alerts_snapshot,
)
from ..users.staff import can_manage_maintenance_meta
from .incident_views import Row, Screen, card, dashboard, notice
from .incidents import check_live, publication, snooze
from .zabbix import ZabbixClient, ZabbixError

PATTERN = (
    r"^inc:(?:list:[0-9]{1,9}|(?:offer|view|skip|check|later|finish|close|partial|down):[0-9a-f]{24}"
    r"|(?:close|partial|down):[0-9a-f]{24}:[0-9a-f]{16})$"
)


async def _verify(row: Row) -> str:
    async with ZabbixClient(ZABBIX_API_URL, ZABBIX_API_TOKEN) as client:
        hosts = await client.hosts()
        if not hosts or not set(row["hosts"]).issubset({host.id for host in hosts}):
            return "Не удалось проверить все затронутые серверы. Повторите проверку позже."
        problems = await client.problems(hosts, staff=True)
        recovered = {}
        if row["state"] != "proposed":
            recovered = await client.recoveries({row["event_id"]: row["trigger_id"]}, hosts)
        if row["state"] == "announced":
            if recovered:
                return "🟢 Восстановление обнаружено. После следующего опроса откройте инцидент для завершения."
            return "🔴 Восстановление пока не подтверждено."
        return check_live(row, hosts, problems, recovered)


async def _preview(row: Row, actor: int, template: str, confirmation: str) -> Screen:
    if row["state"] == "announced":
        return notice("Инцидент уже объявлен.")
    if (template == "close") != (row["state"] == "recovery_pending"):
        return notice("Состояние инцидента изменилось. Обновите список.")
    if message := await _verify(row):
        return notice(message)

    def apply(data: ImportantData) -> tuple[str, int, str, bool]:
        current = data.zabbix_alerts.get("incidents", {}).get(row["key"])
        before = current.get("state") if current else None
        result = publication(data, row, actor, template, confirmation)
        return *result, bool(current and current.get("state") != before)

    if template == "close" and confirmation:
        async with incident_delivery_lock(row["key"]):
            text, count, digest, changed = await update_important_data(apply)
    else:
        text, count, digest, changed = await update_important_data(apply)
    if changed:
        logger.info(
            "Incident closed" if template == "close" else "Incident announced",
            extra={"user_id": actor, "total": count, "action": "incident_" + template},
        )
    if not digest:
        suffix = f"\nВ очереди получателей — {count}." if count else ""
        return notice(text + suffix)
    title = (
        "Состав получателей изменился. Проверьте рассылку ещё раз." if confirmation else "📢 Предпросмотр уведомления"
    )
    preview = f"{title}\n\n{text}\n\n👥 Получателей — {count}"
    key = row["key"]
    return preview, InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "✅ Подтвердить и отправить" if count else "✅ Завершить без рассылки",
                    callback_data=f"inc:{template}:{key}:{digest}",
                )
            ],
            [btn_back(f"inc:view:{key}")],
        ]
    )


async def _screen(actor: int, action: str, key: str, confirmation: str) -> Screen:
    manager = can_manage_maintenance_meta(checked_staff(get_user_meta_copy(actor)))
    endpoint = endpoint_key()
    if action == "list":
        records = zabbix_alerts_snapshot().get("incidents", {})
        visible = [
            r
            for r in records.values()
            if r["endpoint"] == endpoint
            and r["state"] != "resolved"
            and (r["state"] != "proposed" or (manager and r.get("eligible")))
        ]
        return dashboard(sorted(visible, key=lambda r: -r["started_at"]), int(key))
    row = get_incident_copy(key)
    if not row or row.get("endpoint") != endpoint:
        return notice("Предложение больше не актуально.")
    if row["state"] == "resolved":
        return notice("✅ Инцидент уже завершён.")
    if action not in {"view", "check"} or row["state"] == "proposed":
        checked_staff(get_user_meta_copy(actor), can_manage_maintenance_meta)
    if action == "later":
        if await update_important_data(lambda data: snooze(data, key, actor)):
            return notice("⏳ Напоминание запланировано через 15 минут.")
        return notice("Состояние инцидента изменилось.")
    if action == "skip":
        return notice("Предложение пропущено. Оно остаётся доступным в разделе «Инциденты».")
    if action == "check":
        result = await _verify(row)
        if result:
            return notice(result)
    if action in {"view", "offer", "check"}:
        if row["state"] == "proposed" and not row.get("eligible"):
            return notice("Событие больше не соответствует условиям объявления инцидента.")
        return card(row, manager)
    return await _preview(row, actor, "close" if action == "finish" else action, confirmation)


@require_admin
async def incident_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    actor = get_user_id(update)
    if not actor or not query or not isinstance(query.data, str) or not re.fullmatch(PATTERN, query.data):
        return
    _, action, key, *confirmation = query.data.split(":")
    if action != "skip":
        await query.answer()
    try:
        text, markup = await _screen(actor, action, key, confirmation[0] if confirmation else "")
    except ZabbixError as error:
        logger.warning("Incident verification failed: %s", error)
        text, markup = notice("Не удалось проверить состояние в Zabbix. Повторите попытку позже.")
    checked_staff(
        get_user_meta_copy(actor), can_manage_maintenance_meta if action not in {"list", "view", "check"} else None
    )
    preview = LinkPreviewOptions(is_disabled=True)
    result: Any
    try:
        if action == "skip":
            await query.answer(text)
            await query.edit_message_reply_markup(reply_markup=markup)
            return
        if action in {"offer", "finish", "later", "check"} and update.effective_message:
            result = await update.effective_message.reply_text(text, reply_markup=markup, link_preview_options=preview)
        else:
            result = await query.edit_message_text(text, reply_markup=markup, link_preview_options=preview)
    except BadRequest as error:
        if "message is not modified" in str(error).lower():
            return
        raise
    await record_navigation_result(update, result)
