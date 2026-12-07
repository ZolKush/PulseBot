"""Telegram screens and explicit confirmations for the RemnaWave owner tools."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.ext import ContextTypes

from ..bot.guards import get_user_id, require_owner
from ..bot.ui import format_dt_human
from ..messaging.message_cleanup import record_navigation_result
from ..subscriptions.requests.state import parse_input_datetime
from .access import OwnerRequired, owner
from .administration import Administration, OwnerAction
from .client import PanelError
from .migration import BindingConflict
from .models import MAX_API_INTEGER
from .queue import OPERATION
from .usernames import USERNAME_FORMAT, USERNAME_TAKEN, validate_username

CALLBACK = (
    r"^rw:(?:home|check|sync|dry|report|pause|resume|help|"
    r"(?:unlinked|issues|queue|journal):[0-9]{1,6}|retry:[0-9]{1,15}|(?:apply|confirm):[0-9a-f]{24})$"
)

_HELP = (
    "Управление аккаунтами RemnaWave\n\n"
    "/remnawave bind <Telegram ID> <ID RemnaWave> [прежний ID RemnaWave]\n"
    "Привязать готовый аккаунт. Укажите прежний ID, чтобы явно заменить существующую связь.\n\n"
    "/remnawave name <Telegram ID> <Name_Surname>\n"
    "Назначить или изменить имя будущего аккаунта.\n\n"
    "/remnawave create <Telegram ID> <ДД.ММ.ГГГГ ЧЧ:ММ>\n"
    "Создать аккаунт по шаблону и привязать его. Дата указывается в часовом поясе бота.\n\n"
    "/remnawave accept <номер операции>\n"
    "Завершить конфликтную операцию по текущему сроку, если вы уже вручную учли оплату в панели."
)
_ERRORS = {
    "preview_expired": "Подтверждение устарело. Запустите проверку или откройте действие заново.",
    "preview_changed": "Данные изменились после проверки. Выполните Dry Run повторно.",
    "sync_busy": "Уже выполняется операция RemnaWave. Текущие результаты доступны в разделе.",
    "sync_unavailable": "Автоматические операции отключены в конфигурации или SQLite не готова.",
    "binding_conflict": "Обнаружена существующая или изменившаяся связь.",
    "telegram_conflict": "Telegram ID конфликтует с существующей записью в панели.",
    "local_missing": "Клиент ZeroNet не найден или недоступен для этой операции.",
    "local_changed": "Данные клиента изменились. Проверьте карточку и повторите проверку.",
    "panel_changed": "Данные панели изменились. Проверьте состояние подписки.",
    "panel_user_missing": "Панель подтвердила отсутствие этого аккаунта.",
    "needs_link": "Нужна проверка существующей ссылки и привязка.",
    "local_only": "Подписка есть только в ZeroNet.",
    "deleted": "Панель подтвердила удаление аккаунта.",
    "different_panel": "Связь или платёж относятся к другому адресу панели.",
    "identity_changed": "Изменилась идентичность аккаунта панели.",
    "existing_subscription": "У клиента уже была подписка или есть операция в очереди.",
    "invalid_username": USERNAME_FORMAT,
    "username_required": "Назначьте имя командой /remnawave name <Telegram ID> <Name_Surname>.",
    "username_taken": USERNAME_TAKEN + " Используйте /remnawave name <Telegram ID> <Name_Surname>.",
    "username_locked": "Результат отправленного запроса требует сверки. Имя операции сохранено.",
    "existing_panel_account": "Найден аккаунт панели. Проверьте его и выполните привязку.",
    "payment_in_flight": "Сначала сверяйте уже начатую платёжную операцию.",
    "activation_time_uncertain": "Время начала доступа требует сверки владельцем.",
    "activation_unconfirmed": "Панель пока не подтверждает действующий доступ.",
    "fixed_end_past": "Согласованная дата уже прошла.",
    "fixed_end_not_extension": "Согласованная дата не увеличивает действующий срок.",
    "disabled": "Аккаунт приостановлен в панели.",
    "limited": "Достигнут лимит трафика.",
    "retry_limit": "Попытки исчерпаны. Проверьте панель и повторите операцию.",
    "operation_missing": "Операция уже завершена или отсутствует.",
    "earlier_operation_pending": "Сначала завершите более раннюю операцию этого клиента.",
}


def _date(value: int | None) -> str:
    return format_dt_human(datetime.fromtimestamp(value, tz=timezone.utc).isoformat()) if value else "—"


def _button(text: str, action: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text, callback_data=f"rw:{action}")


def _back() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[_button("⬅️ RemnaWave", "home")]])


def _dashboard(stats: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    if not stats["enabled"]:
        mode = "режим предварительной проверки"
    elif not stats["storage_ready"]:
        mode = "сбой подготовки SQLite"
    else:
        mode = "приостановлена" if stats["paused"] else "включена"
    webhook = "отключён"
    if stats["webhook_enabled"]:
        webhook = "ожидает событий" if stats["webhook_listening"] else "слушатель недоступен"
    if stats.get("last_webhook") and stats["webhook_listening"]:
        webhook = f"последнее событие {_date(stats['last_webhook'])}"
    ms = stats.get("latency_ms")
    unlinked = stats["unlinked"]
    lines = [
        "⚙️ RemnaWave",
        "",
        f"API: {'доступно' if stats['connected'] else 'ожидает сверки или недоступно'}"
        + (f" · {ms} мс" if ms is not None else ""),
        f"Автоматическая сверка: {mode}",
        f"Webhooks: {webhook}",
        f"Последняя попытка: {_date(stats.get('last_attempt'))}",
        f"Успешная сверка: {_date(stats.get('last_success'))}",
        f"Связано: {stats['linked']} · без связи: {unlinked if unlinked is not None else '—'}",
        f"Расхождения: {stats['issues']} · платёжные и ручные операции: {stats['pending']} (на проверке: {stats['held']})",
        f"Ошибок подряд: {stats['errors']} · возраст старейшей операции: {stats['oldest_operation_seconds']} с",
        "Операции клиентов: " + ("доступны" if stats["available"] else "на паузе или действует прежний режим"),
    ]
    rows = [
        [_button("Проверить API", "check"), _button("Dry Run", "dry"), _button("Отчёт миграции", "report")],
        [_button("Несвязанные", "unlinked:0"), _button("Расхождения", "issues:0")],
        [_button("Очередь операций", "queue:0"), _button("Журнал", "journal:0")],
        [_button("Создание, привязка и сверка оплаты", "help")],
    ]
    if stats["storage_ready"] and stats["enabled"]:
        paused = stats["paused"]
        rows.insert(
            1,
            [
                _button("Синхронизировать", "sync"),
                _button("Возобновить" if paused else "Приостановить", "resume" if paused else "pause"),
            ],
        )
    rows.append([InlineKeyboardButton("⬅️ Администрирование", callback_data="administration:show")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def _list(admin: Administration, actor_id: int, section: str, page: int) -> tuple[str, InlineKeyboardMarkup]:
    entries, more = await admin.read_page(actor_id, section, page)
    title = {
        "queue": "Очередь операций",
        "unlinked": "Несвязанные аккаунты",
        "issues": "Расхождения",
        "journal": "Журнал",
    }
    lines = [f"RemnaWave · {title[section]}", ""]
    rows: list[list[InlineKeyboardButton]] = []
    for entry in entries:
        if section == "queue":
            operation = entry[OPERATION]
            code = operation.get("conflict")
            phase = _ERRORS.get(code, code) if code else "ожидает сверки"
            end = (operation.get("plan") or {}).get("target") or operation.get("fixed_end")
            lines.append(f"#{entry['id']} · ZeroNet #{entry['user_id']} · {phase} · попыток {operation['attempts']}")
            if end:
                lines.append(f"Расчётный срок до {format_dt_human(end)}")
            if operation.get("username"):
                lines.append(f"Имя создаваемого аккаунта: {operation['username']}")
            if code:
                rows.append([_button(f"Сверить и повторить #{entry['id']}", f"retry:{entry['id']}")])
        elif section == "unlinked":
            lines.append(f"#{entry[0]} · {entry[1]}")
        elif section == "issues":
            lines.append(f"ZeroNet #{entry[0]} · панель #{entry[1] or '—'} · {_ERRORS.get(entry[2], entry[2])}")
        else:
            lines.append(f"{_date(entry[0])} · {entry[1]}" + (f" · {entry[2]}" if entry[2] is not None else ""))
    if not entries:
        lines.append("Записей на этой странице нет.")
    arrows = []
    if page:
        arrows.append(_button("⬅️ Назад", f"{section}:{page - 1}"))
    if more:
        arrows.append(_button("Дальше ➡️", f"{section}:{page + 1}"))
    if arrows:
        rows.append(arrows)
    rows.append([_button("⬅️ RemnaWave", "home")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _action(args: list[str], actor_id: int) -> tuple[OwnerAction, str]:
    def numeric(value: str) -> int:
        if not re.fullmatch(r"[1-9][0-9]{0,15}", value) or int(value) > MAX_API_INTEGER:
            raise BindingConflict("invalid_action")
        return int(value)

    if len(args) in {3, 4} and args[0] == "bind":
        uid, remote_id = numeric(args[1]), numeric(args[2])
        previous = numeric(args[3]) if len(args) == 4 else None
        summary = f"Привязать ZeroNet #{uid} к аккаунту панели #{remote_id}?"
        if previous is not None:
            summary += f" Прежняя связь #{previous} будет заменена."
        return OwnerAction(actor_id, "bind", uid, remote_id=remote_id, previous_id=previous), summary
    if len(args) == 3 and args[0] == "name":
        uid, username = numeric(args[1]), validate_username(args[2])
        return OwnerAction(
            actor_id, "name", uid, username=username
        ), f"Зарезервировать имя {username} для ZeroNet #{uid}?"
    if len(args) == 4 and args[0] == "create":
        uid = numeric(args[1])
        end = parse_input_datetime(" ".join(args[2:]))
        if end is not None:
            return OwnerAction(
                actor_id, "create", uid, end=end
            ), f"Создать аккаунт для ZeroNet #{uid} до {format_dt_human(end.isoformat())}?"
    if len(args) == 2 and args[0] == "accept":
        key = numeric(args[1])
        return OwnerAction(
            actor_id, "accept", key
        ), f"Операция #{key}. Подтвердите, что оплаченный срок уже учтён в панели."
    raise BindingConflict("invalid_action")


@require_owner
async def remnawave_command(update: Update, context: ContextTypes.DEFAULT_TYPE, *, admin: Administration) -> None:
    uid, message = get_user_id(update), update.effective_message
    if uid is None or message is None:
        return
    try:
        if context.args:
            action, text = _action(context.args, uid)
            nonce = admin.stage(uid, action)
            markup = InlineKeyboardMarkup([[_button("Подтвердить", f"confirm:{nonce}")], [_button("Отмена", "home")]])
        else:
            text, markup = _dashboard(await admin.metrics(uid))
    except BindingConflict as error:
        text, markup = _ERRORS.get(error.code, _HELP), _back()
    except OwnerRequired:
        return
    result = await message.reply_text(text, reply_markup=markup)
    await record_navigation_result(update, result)


@require_owner
async def remnawave_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, *, admin: Administration) -> None:
    uid, query = get_user_id(update), update.callback_query
    if uid is None or query is None or not re.fullmatch(CALLBACK, query.data or ""):
        return
    await query.answer()
    _, action, *rest = str(query.data).split(":")
    markup = _back()
    try:
        if action == "home":
            text, markup = _dashboard(await admin.metrics(uid))
        elif action == "check":
            duration = await admin.probe(uid)
            text = f"Чтение через API подтверждено · {duration} мс."
        elif action == "sync":
            text = f"Синхронизация завершена. Обновлено записей: {await admin.synchronize(uid)}."
        elif action == "dry":
            preview = await admin.dry_run(uid)
            count = sum(row.status == "link" for row in preview.rows)
            text = f"Проверено подписок: {len(preview.rows)}. Связей к применению: {count}. Откройте отчёт."
            rows = [[_button("Открыть отчёт", "report")]]
            if count:
                rows.append([_button("Подтвердить применение", f"apply:{preview.nonce}")])
            rows.append([_button("⬅️ RemnaWave", "home")])
            markup = InlineKeyboardMarkup(rows)
        elif action == "report":
            report = admin.report(uid)
            message = update.effective_message
            if message:
                await message.reply_document(InputFile(report.encode(), filename="remnawave-report.txt"))
            return
        elif action == "apply":
            applied = await admin.apply(uid, rest[0])
            text = f"Миграция завершила обработку {len(applied)} записей. Результаты и ошибки есть в отчёте."
            markup = InlineKeyboardMarkup([[_button("Открыть отчёт", "report")], [_button("⬅️ RemnaWave", "home")]])
        elif action in {"pause", "resume"}:
            await admin.pause(uid, action == "pause")
            text, markup = _dashboard(await admin.metrics(uid))
        elif action in {"unlinked", "issues", "queue", "journal"}:
            text, markup = await _list(admin, uid, action, int(rest[0]))
        elif action == "retry":
            await admin.retry(uid, int(rest[0]))
            text = "Операция поставлена на повторную сверку с панелью."
        elif action == "confirm":
            text = await admin.apply_action(uid, rest[0])
        else:
            text = _HELP
        owner(uid)
    except BindingConflict as error:
        text = _ERRORS.get(error.code, f"Действие остановлено · {error.code}.")
    except PanelError as error:
        text = f"Панель не подтвердила действие · {error.code}. Откройте состояние интеграции."
    except OwnerRequired:
        return
    result = await query.edit_message_text(text, reply_markup=markup)
    await record_navigation_result(update, result)
