"""Allowlisted user, request and account data for the owner's workbook."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any

from ...bot.guards import display_name_from_meta
from ...config import TZ
from ...remnawave.account_state import RESERVED_USERNAME, cache_of
from ...remnawave.presentation import hwid_limit_label
from ...remnawave.queue import OPERATION, confirms_calendar_period
from ...storage import CaptchaResult
from ...subscriptions.policy import PLAN_MONTHS, subscription_price
from ...subscriptions.requests.state import parse_datetime
from ..staff import is_admin_meta, is_billing_exempt_meta, is_owner_meta, staff_public_signature, staff_title_label
from ..views import captcha_status_label

Record = dict[str, Any]
Rows = Iterable[Sequence[object]]

_ACCESS_LABELS = {
    "approved": "Одобрен",
    "pending": "Ожидает решения",
    "rejected": "Отклонён",
    "blocked": "Заблокирован",
    "logged_out": "Вышел",
}
_TIER_LABELS = {
    "basic": "Базовый",
    "subscriber": "Подписчик",
    "unlimited_trial": "Бессрочный тест",
}
_REQUEST_KIND_LABELS = {
    "trial": "Тестовый доступ",
    "purchase": "Покупка",
    "renewal": "Продление",
    "remnawave_setup": "Создание аккаунта RemnaWave",
}
_REQUEST_STATUS_LABELS = {
    "pending": "Ожидает решения",
    "claimed": "В обработке",
    "awaiting_link": "Ожидает ссылку",
    "requisites_sent": "Реквизиты отправлены",
    "payment_reported": "Оплата заявлена",
    "activation_pending": "Ожидает активации",
    "approved": "Одобрена",
    "rejected": "Отклонена",
    "cancelled": "Отменена",
}
_REMINDER_LABELS = {"3d": "За 3 дня", "1d": "За 1 день", "15m": "За 15 минут"}

CLIENT_HEADERS = (
    "Telegram ID",
    "Никнейм",
    "Роль",
    "Статус доступа",
    "Cloudflare Turnstile",
    "Дата прохождения Turnstile",
    "Активен",
    "Username",
    "Имя",
    "Фамилия",
    "Email",
    "Должность",
    "Псевдоним",
    "Публичная подпись",
    "Уровень сервиса",
    "Аккаунт подписки",
    "Ссылка настроена",
    "Оплачен",
    "Оплата подтверждена",
    "Подписка до",
    "Подтвердил оплату",
    "Персональная цена, ₽",
    f"Цена за {PLAN_MONTHS} мес., ₽",
    "Тест выдан",
    "Тест до",
    "Тест, часов",
    "Лимит тикетов в месяц",
    "Тикетов за текущий месяц",
    "Последняя авторизация",
    "Запрос доступа",
    "Решение по доступу",
    "Выход",
    "Обновление подписки",
    "Последнее автонапоминание",
    "Срок автонапоминания",
    "Последнее ручное напоминание",
)

REQUEST_HEADERS = (
    "ID заявки",
    "Telegram ID",
    "Клиент",
    "Тип",
    "Статус",
    "Создана",
    "Обновлена",
    "Целевая дата",
    "Оплата заявлена",
    "Рассмотрена",
    "Рассмотрел, ID",
    "Тест, часов",
    "Причина решения",
    "Комментарий",
    "Текущая роль",
    "Сумма, ₽",
    "Срок, мес.",
    "Индивидуальные условия",
    "Точная дата задана",
    "Отсчёт от активации или продления",
    "Оплата подтверждена",
    "Подтвердил оплату",
    "Активирована до",
    "Взята в работу",
    "Взял в работу, ID",
    "Имя в операции RemnaWave",
    "Попыток RemnaWave",
    "Расчётный срок RemnaWave",
    "Конфликт RemnaWave (код)",
)

ACTION_HEADERS = ("Telegram ID", "Пользователь", "Действие", "Когда", "Сотрудник, ID", "Подпись", "Причина блокировки")
_ACTIONS = (
    ("Решение по доступу", "access_reviewed_at", "access_reviewed_by"),
    ("Блокировка", "blocked_at", "blocked_by"),
    ("Смена уровня сервиса", "service_tier_updated_at", "service_tier_updated_by"),
    ("Обновление подписки", "subscription_updated_at", "subscription_updated_by"),
    ("Выдача теста", "trial_issued_at", "trial_issued_by"),
    ("Подтверждение оплаты", "paid_at", "payment_confirmed_by"),
    ("Ручное напоминание", "last_manual_payment_reminder_at", "last_manual_payment_reminder_by"),
)

PANEL_HEADERS = (
    "Telegram ID",
    "Пользователь",
    "ID RemnaWave",
    "Аккаунт подписки",
    "Зарезервированное имя",
    "Расхождение (код)",
    "Сохранённый статус",
    "Аккаунт создан",
    "Срок в панели",
    "Трафик, байт",
    "Лимит трафика, байт",
    "Сброс трафика",
    "Устройств",
    "Лимит HWID",
)


def _date(value: object) -> object:
    """Excel datetimes have no offset. Keep unrecognized legacy values as text."""
    if not value:
        return None
    parsed = parse_datetime(value[:-1] + "+00:00" if isinstance(value, str) and value.endswith("Z") else value)
    return parsed.replace(tzinfo=None) if parsed else value


def _verified_at(captcha: CaptchaResult | None) -> datetime | None:
    if captcha is None or captcha.verified_at is None:
        return None
    try:
        return datetime.fromtimestamp(captcha.verified_at, TZ).replace(tzinfo=None)
    except (OSError, OverflowError, TypeError, ValueError):
        return None


def _yes_no(value: object) -> str:
    return "Да" if value else "Нет"


def _role(meta: Record) -> str:
    if is_owner_meta(meta):
        return "Руководитель сервиса"
    return "Администратор" if is_admin_meta(meta) else "Пользователь"


def client_rows(
    users: Iterable[Record],
    passes: Mapping[int, CaptchaResult] | None,
    settings: Mapping[str, Any],
    ticket_counts: Mapping[int, int],
) -> Rows:
    for meta in users:
        uid = int(meta["user_id"])
        captcha = passes.get(uid, CaptchaResult()) if passes is not None else None
        admin = is_admin_meta(meta)
        exempt = is_billing_exempt_meta(meta)
        access = str(meta.get("access_state") or "")
        tier = str(meta.get("service_tier") or "")
        reminder = str(meta.get("last_auto_payment_reminder_type") or "")
        yield (
            uid,
            meta.get("nickname"),
            _role(meta),
            _ACCESS_LABELS.get(access, access),
            captcha_status_label(captcha.status if captcha else None),
            _verified_at(captcha),
            _yes_no(meta.get("enabled")),
            meta.get("username"),
            meta.get("first_name"),
            meta.get("last_name"),
            meta.get("contact_email"),
            staff_title_label(meta) if admin else None,
            meta.get("staff_alias") if admin else None,
            staff_public_signature(meta) if admin else None,
            _TIER_LABELS.get(tier, tier),
            meta.get("subscription_name"),
            _yes_no(str(meta.get("connection_url") or "").strip()),
            _yes_no(meta.get("is_paid")),
            _date(meta.get("paid_at")),
            "Бессрочно" if exempt or tier == "unlimited_trial" else _date(meta.get("subscription_end_at")),
            meta.get("payment_confirmed_by_name") or meta.get("payment_confirmed_by_id"),
            None if exempt else meta.get("personal_price_rub"),
            None if exempt else subscription_price(settings, meta),
            _date(meta.get("trial_issued_at")),
            _date(meta.get("trial_end_at")),
            meta.get("trial_duration_hours"),
            None if admin else meta.get("monthly_ticket_limit") or "Без ограничений",
            ticket_counts.get(uid, 0),
            _date(meta.get("auth_at")),
            _date(meta.get("access_requested_at")),
            _date(meta.get("access_reviewed_at")),
            _date(meta.get("logged_out_at")),
            _date(meta.get("subscription_updated_at")),
            _date(meta.get("last_auto_payment_reminder_at")),
            _REMINDER_LABELS.get(reminder, reminder),
            _date(meta.get("last_manual_payment_reminder_at")),
        )


def request_rows(requests: Mapping[str, Record], users: Mapping[str, Record]) -> Rows:
    # Legacy indexed stores can hold the request ID only in the record key.
    items = ((int(item.get("id", key)), item) for key, item in requests.items() if isinstance(item, dict))
    for request_id, request in sorted(items, key=lambda pair: pair[0]):
        uid = int(request.get("user_id") or 0)
        meta = users.get(str(uid))
        kind = str(request.get("kind") or "")
        status = str(request.get("status") or "")
        billable = kind in {"purchase", "renewal"}
        approved = billable and status == "approved"
        reviewer = request.get("reviewed_by_id")
        operation = request.get(OPERATION)
        if not isinstance(operation, dict):
            operation = {}
        plan = operation.get("plan")
        planned_end = plan.get("target") if isinstance(plan, dict) else None
        yield (
            request_id,
            uid or None,
            display_name_from_meta(meta) if meta else str(uid or ""),
            _REQUEST_KIND_LABELS.get(kind, kind),
            _REQUEST_STATUS_LABELS.get(status, status),
            _date(request.get("created_at")),
            _date(request.get("updated_at")),
            _date(request.get("target_end_at")),
            _date(request.get("payment_reported_at")),
            _date(request.get("reviewed_at")),
            reviewer,
            request.get("trial_duration_hours"),
            request.get("decision_reason"),
            request.get("comment"),
            _role(meta) if meta else None,
            request.get("amount_rub"),
            request.get("period_months"),
            _yes_no(request.get("custom_terms")) if kind == "purchase" else None,
            _yes_no(request["explicit_end_at"]) if "explicit_end_at" in request else None,
            _yes_no(confirms_calendar_period(request)) if billable else None,
            _date(request.get("payment_confirmed_at") or (request.get("reviewed_at") if approved else None)),
            request.get("payment_confirmed_by_name") or (reviewer if approved else None),
            _date(request.get("activation_end_at") or (request.get("target_end_at") if approved else None)),
            _date(request.get("claimed_at")),
            request.get("claimed_by_id"),
            operation.get("username"),
            operation.get("attempts"),
            _date(planned_end or operation.get("fixed_end")),
            operation.get("conflict"),
        )


def action_rows(users: Iterable[Record]) -> Rows:
    """The profile keeps the latest occurrence of each action, not an audit history."""
    for meta in users:
        for action, timestamp, actor in _ACTIONS:
            actor_id = meta.get(f"{actor}_id")
            signature = meta.get(f"{actor}_name")
            reason = meta.get("blocked_reason") if timestamp == "blocked_at" else None
            if meta.get(timestamp) or actor_id or signature or reason:
                yield (
                    meta["user_id"],
                    display_name_from_meta(meta),
                    action,
                    _date(meta.get(timestamp)),
                    actor_id,
                    signature,
                    reason,
                )


def panel_rows(users: Iterable[Record]) -> Rows:
    for meta in users:
        if not (meta.get("remnawave_id") or meta.get(RESERVED_USERNAME) or meta.get("remnawave_issue")):
            continue
        cache = cache_of(meta)
        traffic_limit = cache.get("traffic_limit")
        yield (
            meta["user_id"],
            display_name_from_meta(meta),
            meta.get("remnawave_id"),
            meta.get("subscription_name"),
            meta.get(RESERVED_USERNAME),
            meta.get("remnawave_issue"),
            cache.get("status"),
            _date(cache.get("created_at")),
            _date(meta.get("subscription_end_at")) if meta.get("remnawave_id") else None,
            cache.get("traffic_used"),
            "Без лимита" if traffic_limit == 0 else traffic_limit,
            cache.get("traffic_strategy"),
            cache.get("hwid_count"),
            hwid_limit_label(cache) if cache else None,
        )
