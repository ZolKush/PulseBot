"""Subscription request cards, payment text, and inline keyboards."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from ...bot.ui import clip_html, clip_html_message, clip_text, html_escape
from ...remnawave.queue import confirms_calendar_period
from ...storage import get_user_meta_copy, product_settings_snapshot
from ...users.staff import is_owner_meta, staff_internal_identity
from ..policy import PLAN_MONTHS, parse_price, standard_price
from . import state

PAYMENT_MESSAGE_MAX_LENGTH = 3500
PAYMENT_MESSAGE_PLACEHOLDERS = ("{amount}", "{months}", "{access_until}")


def service_tier_label(value: object) -> str:
    return {
        "basic": "Базовый доступ",
        "subscriber": "Подписчик",
        "unlimited_trial": "Безлимитный тестовый доступ",
    }.get(str(value or ""), "Неизвестный уровень")


def request_kind_label(value: object) -> str:
    return {
        "trial": "Тестовый доступ",
        "purchase": "Покупка подписки",
        "renewal": "Продление подписки",
    }.get(str(value or ""), "Заявка")


def request_status_label(value: object) -> str:
    return {
        "pending": "ожидает решения",
        "claimed": "обрабатывается",
        "awaiting_link": "ожидает ссылку",
        "requisites_sent": "реквизиты отправлены",
        "payment_reported": "пользователь сообщил об оплате",
        "activation_pending": "оплата подтверждена, ожидается активация",
        "approved": "одобрена",
        "rejected": "отклонена",
        "cancelled": "отменена",
    }.get(str(value or ""), "неизвестно")


def real_user_name(meta: dict[str, Any]) -> str:
    name = " ".join(
        str(part).strip()[:80] for part in (meta.get("first_name"), meta.get("last_name")) if str(part or "").strip()
    )
    return name[:160] or "не указано"


def user_nickname(meta: dict[str, Any]) -> str:
    nickname = str(meta.get("nickname") or "").strip()
    return nickname[:160] or real_user_name(meta)


def request_card(request: dict[str, Any], meta: dict[str, Any]) -> str:
    username = str(meta.get("username") or "").strip().lstrip("@")
    comment = str(request.get("comment") or "").strip()
    lines = [
        f"📥 <b>{html_escape(request_kind_label(request.get('kind')))}</b> · #{request.get('id')}",
        "",
        f"• Статус: <b>{html_escape(request_status_label(request.get('status')))}</b>",
        f"• Никнейм: <b>{html_escape(user_nickname(meta))}</b>",
        f"• Имя Telegram: <b>{html_escape(real_user_name(meta))}</b>",
        f"• Username: <code>{html_escape('@' + username if username else '-')}</code>",
        f"• Telegram ID: <code>{html_escape(str(meta.get('user_id') or request.get('user_id')))}</code>",
        f"• Резервная почта: <code>{html_escape(str(meta.get('contact_email') or '-'))}</code>",
        f"• Допущен: <code>{html_escape(state.datetime_text(meta.get('auth_at')))}</code>",
        f"• Уровень: <b>{html_escape(service_tier_label(meta.get('service_tier')))}</b>",
        f"• Оплата: <b>{'подтверждена' if meta.get('is_paid') else 'не подтверждена'}</b>",
        f"• Тест ранее: <b>{'выдавался' if meta.get('trial_issued_at') else 'не выдавался'}</b>",
        f"• Ссылка: <b>{'назначена' if str(meta.get('connection_url') or '').strip() else 'не назначена'}</b>",
    ]
    if request.get("kind") in {"purchase", "renewal"}:
        amount = parse_price(request.get("amount_rub")) or standard_price(product_settings_snapshot())
        months = request.get("period_months") or PLAN_MONTHS
        lines.extend([f"• Стоимость: <b>{amount} ₽</b>", f"• Срок, мес.: <b>{months}</b>"])
        if request.get("custom_terms"):
            lines.append("• Индивидуальные условия только для этой заявки")
    subscription_name = meta.get("subscription_name")
    if subscription_name:
        lines.append(f"• Аккаунт подписки: <code>{html_escape(subscription_name)}</code>")
    deadline = request.get("activation_end_at") or request.get("target_end_at")
    if confirms_calendar_period(request) and not request.get("activation_end_at"):
        lines.append("• Срок отсчитывается от активации или действующей даты окончания в панели.")
    elif deadline:
        lines.append(f"• Доступ до: <code>{html_escape(state.datetime_text(deadline))}</code>")
    claimed_by = int(request.get("claimed_by_id", 0) or 0)
    if claimed_by:
        claimed_meta = get_user_meta_copy(claimed_by)
        claimed_identity = staff_internal_identity(claimed_meta) if claimed_meta else f"ID {claimed_by}"
        lines.append(f"• Обрабатывает: <code>{html_escape(claimed_identity)}</code>")
    if comment:
        lines.extend(["", "<b>Комментарий пользователя:</b>", clip_html(comment, limit=1400)])
    return clip_html_message("\n".join(lines))


def request_markup(
    request: dict[str, Any], actor_meta: dict[str, Any], *, archive_page: int = 0
) -> InlineKeyboardMarkup:
    request_id = int(request.get("id", 0) or 0)
    user_id = int(request.get("user_id", 0) or 0)
    kind = str(request.get("kind") or "")
    status = str(request.get("status") or "")
    rows: list[list[InlineKeyboardButton]] = []
    if kind == "trial" and status in {"pending", "claimed"}:
        rows.append(
            [
                InlineKeyboardButton("✅ Одобрить", callback_data=f"product:req:approve:{request_id}"),
                InlineKeyboardButton("❌ Отклонить", callback_data=f"product:req:reject:{request_id}"),
            ]
        )
    elif kind == "trial" and status == "awaiting_link":
        actor_id = int(actor_meta.get("user_id", 0) or 0)
        claimed_by = int(request.get("claimed_by_id", 0) or 0)
        if actor_id > 0 and claimed_by == actor_id:
            duration = int(request.get("trial_duration_hours", 24) or 24)
            continue_action = "custom" if is_owner_meta(actor_meta) and duration != 24 else "approve24"
            rows.append(
                [
                    InlineKeyboardButton(
                        "🔗 Продолжить ввод ссылки",
                        callback_data=f"product:req:{continue_action}:{request_id}",
                    ),
                    InlineKeyboardButton("❌ Отклонить", callback_data=f"product:req:reject:{request_id}"),
                ]
            )
    elif kind == "purchase" and status == "pending":
        rows.append([InlineKeyboardButton("✏️ Цена и срок", callback_data=f"product:input:terms:{request_id}")])
        rows.append(
            [
                InlineKeyboardButton(
                    "💳 Отправить реквизиты",
                    callback_data=f"product:req:requisites:{request_id}",
                ),
                InlineKeyboardButton("❌ Отклонить", callback_data=f"product:req:reject:{request_id}"),
            ]
        )
    elif kind == "purchase" and status == "requisites_sent":
        rows.append([InlineKeyboardButton("❌ Отклонить", callback_data=f"product:req:reject:{request_id}")])
    if kind in {"purchase", "renewal"} and status == "payment_reported" and is_owner_meta(actor_meta):
        rows.append(
            [
                InlineKeyboardButton(
                    "✅ Подтвердить оплату",
                    callback_data=f"product:req:confirm:{request_id}",
                ),
                InlineKeyboardButton(
                    "🔎 Платёж не найден",
                    callback_data=f"product:req:notfound:{request_id}",
                ),
            ]
        )
    elif (
        kind in {"purchase", "renewal"}
        and status == "awaiting_link"
        and is_owner_meta(actor_meta)
        and int(request.get("claimed_by_id", 0) or 0) == int(actor_meta.get("user_id", 0) or 0)
    ):
        rows.append(
            [
                InlineKeyboardButton(
                    "🔗 Продолжить ввод ссылки",
                    callback_data=f"product:req:confirm:{request_id}",
                )
            ]
        )
    rows.append([InlineKeyboardButton("👤 Открыть профиль", callback_data=f"users:user:{user_id}")])
    archived = status in state.ARCHIVED_REQUEST_STATUSES
    rows.append(
        [
            InlineKeyboardButton(
                "⬅️ К архиву заявок" if archived else "⬅️ К заявкам",
                callback_data=f"product:requests:archive:{archive_page}" if archived else "product:requests",
            )
        ]
    )
    rows.append([InlineKeyboardButton("🏠 Меню", callback_data="menu:home")])
    return InlineKeyboardMarkup(rows)


def payment_target(settings: dict[str, Any], *, after: datetime | None = None) -> datetime | None:
    floor = after or state.now()
    next_end = state.parse_datetime(settings.get("next_period_end"))
    if next_end and next_end > floor:
        return next_end
    current_end = state.parse_datetime(settings.get("current_period_end"))
    if current_end and current_end > floor:
        return current_end
    return None


def _legacy_payment_template(settings: dict[str, Any]) -> str:
    """Build the former fixed message without discarding deployed settings."""

    bank = str(settings.get("payment_bank") or "").strip()
    recipient = str(settings.get("payment_recipient") or "").strip()
    phone = str(settings.get("payment_phone") or "").strip()
    if not all((bank, recipient, phone)):
        return ""
    return (
        "💳 Оплата подписки\n\n"
        "• Срок, мес.: {months}\n"
        "• Стоимость: {amount} ₽\n"
        "• Доступ до: {access_until}\n\n"
        f"• Банк: {bank}\n"
        f"• Получатель: {recipient}\n"
        f"• Телефон: {phone}\n\n"
        "После перевода нажмите «Я оплатил». Если возникнут вопросы, создайте тикет в поддержку."
    )


def payment_template_from_settings(settings: dict[str, Any]) -> str:
    configured = str(settings.get("payment_message") or "").strip()
    return configured[:PAYMENT_MESSAGE_MAX_LENGTH] if configured else _legacy_payment_template(settings)


def render_payment_template(
    settings: dict[str, Any],
    *,
    access_until: object,
    amount_rub: int | None = None,
    period_months: int = PLAN_MONTHS,
    custom_terms: bool = False,
    access_label: str | None = None,
) -> str:
    """Render a plain-text payment template with a deliberately small placeholder set."""

    rendered = payment_template_from_settings(settings)
    needs_summary = custom_terms or any(placeholder not in rendered for placeholder in PAYMENT_MESSAGE_PLACEHOLDERS)
    replacements = {
        "{amount}": str(amount_rub if amount_rub is not None else standard_price(settings)),
        "{months}": str(period_months),
        "{access_until}": access_label or state.datetime_text(access_until),
    }
    for placeholder, value in replacements.items():
        rendered = rendered.replace(placeholder, value)
    if needs_summary:
        title = "Индивидуальные условия этой оплаты" if custom_terms else "Условия этой оплаты"
        rendered = (
            f"{title}:\n"
            f"• Стоимость: {replacements['{amount}']} ₽\n"
            f"• Срок, мес.: {period_months}\n"
            f"• Доступ до: {replacements['{access_until}']}\n\n" + rendered
        )
    return clip_text(rendered, limit=PAYMENT_MESSAGE_MAX_LENGTH)


def payment_profile_ready(settings: dict[str, Any]) -> bool:
    return bool(payment_template_from_settings(settings))


def payment_message(settings: dict[str, Any], request: dict[str, Any]) -> str:
    return render_payment_template(
        settings,
        access_until=request.get("target_end_at"),
        amount_rub=parse_price(request.get("amount_rub")),
        period_months=int(request.get("period_months") or PLAN_MONTHS),
        custom_terms=bool(request.get("custom_terms")),
        access_label=(
            "по истечении оплаченного срока, начисленного при активации" if confirms_calendar_period(request) else None
        ),
    )


def payment_markup(request_id: int) -> list[list[dict[str, str]]]:
    return [
        [{"text": "✅ Я оплатил", "callback_data": f"subscription:paid:{request_id}"}],
        [{"text": "🎫 Создать тикет", "callback_data": "menu:ticket"}],
    ]


def renewal_markup() -> list[list[dict[str, str]]]:
    return [
        [{"text": "✅ Я оплатил продление", "callback_data": "subscription:renew"}],
        [{"text": "🎫 Создать тикет", "callback_data": "menu:ticket"}],
    ]


__all__ = [
    "PAYMENT_MESSAGE_MAX_LENGTH",
    "PAYMENT_MESSAGE_PLACEHOLDERS",
    "payment_markup",
    "payment_message",
    "payment_profile_ready",
    "payment_template_from_settings",
    "payment_target",
    "real_user_name",
    "renewal_markup",
    "request_card",
    "request_kind_label",
    "request_markup",
    "request_status_label",
    "render_payment_template",
    "service_tier_label",
    "user_nickname",
]
