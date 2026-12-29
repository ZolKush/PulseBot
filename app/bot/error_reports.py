"""Reduce a PTB failure to shareable diagnostics without retaining the update or exception."""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ..config import TZ
from ..runtime.diagnostics import app_path, causes, exception_name, frames, section_for
from .ui import clip_html_message, html_escape

_SECTIONS = {
    "Tickets": "Тикеты",
    "Zabbix": "Мониторинг Zabbix",
    "Maintenance": "Техработы",
    "Administration": "Администрирование",
    "Subscriptions": "Подписки",
    "Access": "Доступ",
    "Users": "Пользователи",
    "Incidents": "Инциденты",
    "Outbox": "Доставка сообщений",
    "Core": "Бот",
    "Scheduler": "Фоновые задачи",
    "Navigation": "Навигация",
    "Storage": "Хранилище",
    "Payments": "Платежи",
    "Config": "Конфигурация",
}
_PREFIXES = {
    "access": "Access",
    "administration": "Administration",
    "staff": "Administration",
    "pref": "Administration",
    "users": "Users",
    "profile": "Users",
    "subscription": "Subscriptions",
    "product": "Subscriptions",
    "ticket": "Tickets",
    "maint": "Maintenance",
    "inc": "Incidents",
    "status": "Zabbix",
    "rw": "RemnaWave",
    "menu": "Navigation",
}
_COMMANDS = {
    "start": "Access",
    "auth": "Access",
    "login": "Access",
    "owner": "Access",
    "logout": "Access",
    "remnawave": "RemnaWave",
    "menu": "Navigation",
    "cancel": "Navigation",
    "help": "Navigation",
    "ticket": "Tickets",
    "maint": "Maintenance",
    "subscription": "Subscriptions",
    "users": "Users",
    "health": "Zabbix",
}
_ACTIONS = {
    "menu:home": "Главное меню",
    "menu:help": "Помощь",
    "menu:status": "Статус серверов",
    "menu:ticket": "Меню тикетов",
    "menu:maint": "Меню техработ",
    "menu:users": "Список пользователей",
    "menu:subscription": "Подписка",
    "ticket:list": "Список тикетов",
    "ticket:adminreply": "Ответ сотрудника",
    "ticket:userreply": "Ответ пользователя",
    "ticket:transfer_to": "Передача тикета",
    "ticket:archive": "Архив тикетов",
    "status:host": "Просмотр сервера",
    "status:alert": "Просмотр оповещения",
    "users:user": "Карточка пользователя",
    "users:cfg": "Карточка пользователя",
    "users:export": "Выгрузка пользователей",
    "product:req": "Обработка заявки",
    "product:confirm": "Подтверждение операции",
    "subscription:connection": "Просмотр подключения",
    "subscription:trial": "Запрос теста",
    "subscription:buyconfirm": "Подтверждение покупки",
    "maint:scope": "Выбор серверов",
    "maint:endconfirm": "Завершение техработ",
    "maint:urgency": "Выбор срочности",
    "maint:mode": "Выбор режима техработ",
    "inc:down": "Объявление недоступности",
    "inc:partial": "Объявление о перебоях",
    "inc:finish": "Проверка восстановления",
    "inc:view": "Карточка инцидента",
    "ticket:open": "Открытие обращения",
    "ticket:close": "Закрытие обращения",
    "ticket:take": "Назначение тикета",
    "access:request": "Заявка на доступ",
    "access:approve": "Подтверждение доступа",
    "status:metrics": "Просмотр метрик",
    "status:problems": "Просмотр проблем",
    "subscription:paid": "Сообщение об оплате",
    "subscription:renew": "Продление подписки",
    "subscription:buy": "Покупка подписки",
    "product:requests": "Просмотр заявок",
    "rw:sync": "Синхронизация",
    "rw:check": "Проверка API",
    "rw:confirm": "Подтверждение операции",
    "inc:close": "Завершение инцидента",
    "maint:extend": "Продление техработ",
}
_JOBS = {
    "maint_active_reminder": "Maintenance",
    "maint_schedule_tick": "Maintenance",
    "auth_prune": "Access",
    "outbox_delivery": "Outbox",
    "ticket_orphan_release": "Tickets",
    "subscription_lifecycle": "Subscriptions",
    "zabbix_problem_alerts": "Zabbix",
    "captcha_cleanup": "CAPTCHA",
    "message_cleanup": "Navigation",
    "remnawave_sync": "RemnaWave",
    "remnawave_queue": "RemnaWave",
    "error_summaries": "Scheduler",
}


def update_action(update: Any) -> tuple[str, str, str]:
    """Only known route names may leave the handler. No arguments, text, IDs or nonces."""
    if update is None:
        return "Telegram", "polling", "Получение обновлений"
    query = getattr(update, "callback_query", None)
    if query is not None:
        data = getattr(query, "data", None)
        parts = data.split(":", 2) if isinstance(data, str) else []
        prefix = parts[0] if parts else ""
        section = _PREFIXES.get(prefix, "Telegram")
        route = ":".join(parts[:2])
        if route in _ACTIONS:
            if prefix == "menu":
                section = _PREFIXES.get(parts[1], "Navigation")
            elif route in {"subscription:paid", "subscription:renew"}:
                section = "Payments"
            return section, route.replace(":", "_"), _ACTIONS[route]
        return section, "callback", "Обработка кнопки"
    text = getattr(getattr(update, "effective_message", None), "text", None)
    if isinstance(text, str) and text.startswith("/"):
        command = text.split(maxsplit=1)[0][1:].partition("@")[0].lower()
        if command in _COMMANDS:
            return _COMMANDS[command], f"cmd_{command}", f"Команда /{command}"
        return "Telegram", "command", "Обработка команды"
    return "Telegram", "message", "Обработка сообщения"


@dataclass(frozen=True)
class ErrorReport:
    code: str
    time: datetime
    section: str
    action: str
    label: str
    error_type: str
    location: str
    function: str
    user_id: int | None
    job: str | None

    @property
    def owner_only(self) -> bool:
        return self.section == "RemnaWave"

    @property
    def key(self) -> tuple[str, ...]:
        return self.section, self.action, self.error_type, self.location, self.function

    @property
    def title(self) -> str:
        return _SECTIONS.get(self.section, self.section)

    def card(self) -> str:
        lines = [
            "🚨 <b>Необработанная ошибка</b>",
            "",
            f"🔖 Код · <code>{self.code}</code>",
            f"🕒 Время · {self.time:%d.%m.%Y %H:%M:%S %Z}",
            "",
            f"📂 Раздел · {self.title}",
            f"⚙️ Действие · {html_escape(self.label)}",
        ]
        if self.job:
            lines.append(f"⏱ Задача · <code>{html_escape(self.job)}</code>")
        elif self.user_id is not None:
            lines.append(f"👤 Telegram ID · <code>{self.user_id}</code>")
        lines.extend(["🔴 Тип · <code>" + html_escape(self.error_type) + "</code>", ""])
        if self.location:
            lines.extend(
                [
                    "📍 <b>Место возникновения</b>",
                    f"<code>{html_escape(self.location)}</code>",
                    f"Функция · <code>{html_escape(self.function)}</code>",
                    "",
                ]
            )
        lines.append("Подробности доступны в серверном журнале по коду ошибки.")
        return clip_html_message("\n".join(lines))


def describe_error(update: Any, context: Any) -> ErrorReport:
    error = context.error
    raw_job = getattr(getattr(context, "job", None), "name", None)
    job = None
    uid = None
    if isinstance(raw_job, str) and raw_job:
        job = raw_job if raw_job in _JOBS else "background_job"
        section, action, label = _JOBS.get(job, "Scheduler"), job, "Фоновая задача"
        if raw_job.startswith("remnawave_"):
            section = "RemnaWave"
    else:
        section, action, label = update_action(update)
        uid = getattr(getattr(update, "effective_user", None), "id", None)
    location = function = ""
    external_location = external_function = ""
    if isinstance(error, BaseException):
        for cause in causes(error):
            for filename, line, name in frames(cause.__traceback__):
                path = app_path(filename)
                if path == "messaging/telegram_network.py":
                    continue
                if not path:
                    if cause is error and "site-packages" in filename:
                        external_location, external_function = f"{Path(filename).name}:{line}", name
                    continue
                source = section_for(path)
                if source == "RemnaWave" or section in {"Telegram", "Scheduler"}:
                    section = source
                if cause is error or not location:
                    location, function = f"{path}:{line}", name
    if not location:
        location, function = external_location, external_function
    return ErrorReport(
        "ERR-" + secrets.token_hex(4).upper(),
        datetime.now(TZ),
        section,
        action,
        label,
        exception_name(error),
        location,
        function,
        uid if type(uid) is int else None,
        job,
    )
