"""Owner-only handlers for exporting client records."""

from __future__ import annotations

import asyncio
from datetime import datetime
from io import BytesIO

from telegram import InputFile, Update
from telegram.ext import ContextTypes

from ...bot.guards import get_user_id, require_owner
from ...config import TZ
from ...persistence.errors import PersistenceError
from ...persistence.workers import run_worker
from ...runtime.logging import logger
from ...storage import (
    UserData,
    append_audit_entry,
    authorized_users_snapshot,
    captcha_passes_snapshot,
    get_user_meta_copy,
    product_settings_snapshot,
    service_requests_snapshot,
    ticket_creations_snapshot,
    update_user_data,
)
from ..staff import is_active_admin_meta, is_admin_meta, is_owner_meta
from .client_export import build_client_workbook, client_export_filename

_export_lock = asyncio.Lock()


@require_owner
async def export_clients_xlsx_cb(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    chat = update.effective_chat
    actor_id = get_user_id(update)
    if query is None or chat is None or actor_id is None or chat.id != actor_id:
        return
    if _export_lock.locked():
        await query.answer("Выгрузка уже выполняется.")
        return
    async with _export_lock:
        await query.answer("Формирую таблицу…")
        await _export(context, actor_id)


async def _export(context: ContextTypes.DEFAULT_TYPE, actor_id: int) -> None:
    # Take the in-memory snapshots together before yielding to the CAPTCHA reader.
    # A user registering during that read must not appear without their pass.
    generated_at = datetime.now(TZ)
    users = authorized_users_snapshot()
    requests = service_requests_snapshot()
    settings = product_settings_snapshot()
    ticket_creations = ticket_creations_snapshot()
    try:
        passes = await captcha_passes_snapshot()
    except PersistenceError:
        logger.warning("Could not read CAPTCHA statuses for user export")
        passes = None

    admin_count = sum(is_admin_meta(meta) for meta in users.values())
    content, user_count, request_count = await run_worker(
        build_client_workbook,
        users,
        requests,
        generated_at=generated_at,
        captcha_passes=passes,
        settings=settings,
        ticket_creations=ticket_creations,
    )
    actor = get_user_meta_copy(actor_id)
    if not is_owner_meta(actor) or not is_active_admin_meta(actor):
        return
    filename = client_export_filename(generated_at)
    warning = "\nСтатусы Turnstile временно недоступны." if passes is None else ""
    await context.bot.send_document(
        chat_id=actor_id,
        document=InputFile(BytesIO(content), filename=filename),
        caption=(
            f"Пользователей: {user_count}, из них сотрудников: {admin_count} (включая руководителя).\n"
            f"Заявок: {request_count}. Сформировано {generated_at:%d.%m.%Y %H:%M}.{warning}"
        ),
    )

    def _audit(data: UserData) -> None:
        append_audit_entry(
            data,
            action="clients_exported",
            actor_meta=actor,
            details={
                "user_count": user_count,
                "client_count": user_count - admin_count,
                "admin_count": admin_count,
                "request_count": request_count,
                "filename": filename,
            },
        )

    await update_user_data(_audit)


__all__ = ["export_clients_xlsx_cb"]
