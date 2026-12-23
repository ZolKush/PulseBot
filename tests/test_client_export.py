from __future__ import annotations

import subprocess
import sys
from datetime import datetime, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from telegram.constants import ChatType

from app import storage
from app.administration.views import administration_markup
from app.config import TZ
from app.persistence.errors import PersistenceError
from app.users.admin import export_handlers
from app.users.admin.client_export import build_client_workbook
from app.users.staff import STAFF_DISPLAY_TITLE_ALIAS, STAFF_TITLE_LEAD
from tests.product_support import _admin, _callback_names, _callback_update, _user

_CALLBACK = "users:export:xlsx"


def test_bot_startup_does_not_load_excel() -> None:
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from app.bot.application import build_application; "
            "build_application(); assert 'openpyxl' not in sys.modules",
        ],
        check=True,
    )


def _update(uid: int = 1):
    update, context = _callback_update(uid, _CALLBACK)
    context.bot = SimpleNamespace(send_document=AsyncMock())
    return update, context


def _records(sheet):
    headers, *rows = sheet.values
    assert len(set(headers)) == len(headers)
    assert sheet.freeze_panes == "C2"
    assert sheet.auto_filter.ref == f"A1:{get_column_letter(len(headers))}{len(rows) + 1}"
    return [dict(zip(headers, row, strict=True)) for row in rows]


async def _verify(uid: int) -> None:
    nonce = await storage.captcha_session(uid)
    assert await storage.captcha_claim(uid, nonce, f"test-{uid}")
    assert await storage.captcha_finish(uid, nonce, f"test-{uid}", success=True)


@pytest.mark.asyncio
async def test_owner_receives_all_profiles_and_requests_even_after_captcha_disabled(isolated_storage) -> None:
    owner = _admin(1, admin_level="owner")
    staff = _admin(
        12,
        access_state="logged_out",
        staff_title=STAFF_TITLE_LEAD,
        staff_alias="Иван",
        staff_display_mode=STAFF_DISPLAY_TITLE_ALIAS,
    )
    assert _CALLBACK in _callback_names(administration_markup(owner))
    assert _CALLBACK not in _callback_names(administration_markup(_admin(2)))
    await storage.upsert_user_meta(1, owner)
    storage.initialize_storage(storage.storage_data_dir(), captcha_enabled=True)
    await _verify(12)
    await _verify(77)  # Passed CAPTCHA without applying for access.
    storage.initialize_storage(storage.storage_data_dir(), captcha_enabled=False)
    passes = await storage.captcha_passes_snapshot()

    def seed(data):
        data.authorized_users.update({"12": staff, "3": _user(3, access_state="blocked", monthly_ticket_limit=5)})
        data.product_settings["standard_price_rub"] = 440
        data.service_requests.update(
            {
                "4": {"id": 4, "user_id": 12, "kind": "renewal", "status": "payment_reported", "amount_rub": 310},
                "2": {"id": 2, "user_id": 1, "kind": "purchase", "status": "cancelled"},
                "7": {"id": 7, "user_id": 3, "kind": "trial", "status": "pending"},
            }
        )

    await storage.update_user_data(seed)
    await storage.set_ticket_record(
        1,
        {
            "id": 1,
            "user_id": 3,
            "status": "closed",
            "created_at": datetime.now(TZ).isoformat(),
            "messages": [{"text": "PRIVATE_TICKET"}],
        },
    )
    update, context = _update()
    await export_handlers.export_clients_xlsx_cb(update, context)

    context.bot.send_document.assert_awaited_once()
    sent = context.bot.send_document.await_args.kwargs
    assert sent["chat_id"] == 1
    assert "Пользователей: 3" in sent["caption"] and "сотрудников: 2" in sent["caption"]
    assert "Заявок: 3" in sent["caption"]
    document = sent["document"]
    assert document.filename.startswith("maintbot_clients_")
    workbook = load_workbook(BytesIO(document.input_file_content))
    users = _records(workbook["Клиенты"])
    assert [row["Telegram ID"] for row in users] == [1, 3, 12]
    manager, blocked, admin = users
    assert manager["Роль"] == manager["Должность"] == "Руководитель сервиса"
    assert manager["Подписка до"] == "Бессрочно" and manager["Цена за 3 мес., ₽"] is None
    assert manager["Cloudflare Turnstile"] == "Проверка не требовалась"
    assert manager["Дата прохождения Turnstile"] is None
    assert blocked["Статус доступа"] == "Заблокирован"
    assert blocked["Cloudflare Turnstile"] == "Нет подтверждения"
    assert blocked["Лимит тикетов в месяц"] == 5 and blocked["Тикетов за текущий месяц"] == 1
    assert blocked["Цена за 3 мес., ₽"] == 440
    assert admin["Роль"] == "Администратор" and admin["Активен"] == "Нет"
    assert admin["Публичная подпись"] == "Ведущий инженер сопровождения «Иван»"
    assert admin["Псевдоним"] == "Иван"
    assert admin["Cloudflare Turnstile"] == "✅ Пройдена"
    assert admin["Дата прохождения Turnstile"] == datetime.fromtimestamp(passes[12].verified_at, TZ).replace(
        tzinfo=None
    )
    requests = _records(workbook["Заявки"])
    assert [row["Telegram ID"] for row in requests] == [1, 12, 3]
    assert requests[0]["Сумма, ₽"] is None
    assert requests[1]["Сумма, ₽"] == 310
    assert requests[1]["Текущая роль"] == "Администратор"
    assert "PRIVATE_TICKET" not in str(users)
    audit = storage.audit_log_snapshot()[-1]
    assert audit["action"] == "clients_exported" and audit["actor_id"] == 1
    assert audit["details"] == {
        "client_count": 1,
        "user_count": 3,
        "admin_count": 2,
        "request_count": 3,
        "filename": document.filename,
    }


def test_export_preserves_terms_actors_and_panel_state_without_sensitive_data() -> None:
    now = datetime(2026, 12, 20, 10, tzinfo=TZ)
    month = now.replace(day=1, hour=0)
    stamp = now.astimezone(timezone.utc).isoformat()
    uid = 1234567890123456
    profile = _user(
        uid,
        nickname="=1+2",
        personal_price_rub=375,
        connection_url="https://example.test/PRIVATE_LINK",
        service_tier="subscriber",
        access_reviewed_by_id=3,
        access_reviewed_by_name="Инженер",
        access_reviewed_at=stamp,
        last_manual_payment_reminder_by_id=5,
        last_manual_payment_reminder_at=stamp,
        last_auto_payment_reminder_type="1d",
        subscription_name="Example_User",
        remnawave_id=54,
        remnawave_issue="telegram_conflict",
        remnawave_cache={
            "status": "ACTIVE",
            "traffic_limit": 0,
            "traffic_used": 0,
            "hwid_count": 0,
            "hwid_limit": 0,
            "source": "PRIVATE_SOURCE",
            "short_uuid": "PRIVATE_UUID",
            "url_digest": "PRIVATE_DIGEST",
        },
    )
    users = {str(uid): profile, "4": _user(4, remnawave_reserved_username="Future_User")}
    requests = {
        "1": {
            "id": 1,
            "user_id": uid,
            "kind": "purchase",
            "status": "approved",
            "amount_rub": 500,
            "period_months": 2,
            "custom_terms": True,
            "explicit_end_at": True,
            "payment_confirmed_at": stamp,
            "activation_end_at": stamp,
            "target_end_at": "2026-12-19T13:00:00+00:00",
            "comment": "+cmd\x00",
        },
        "2": {
            "id": 2,
            "user_id": 4,
            "kind": "remnawave_setup",
            "status": "activation_pending",
            "remnawave_operation": {
                "conflict": "username_taken",
                "attempts": 0,
                "source": "PRIVATE_OP",
                "username": "Old_Name",
            },
        },
        "3": {"user_id": 99, "kind": "renewal", "status": "approved", "reviewed_at": stamp},
    }
    dates = [month - timedelta(seconds=1), month, now, month.replace(year=2027, month=1)]
    content, user_count, request_count = build_client_workbook(
        users,
        requests,
        generated_at=now,
        ticket_creations=[(str(uid), dt.astimezone(timezone.utc).isoformat()) for dt in dates],
    )
    assert (user_count, request_count) == (2, 3)
    workbook = load_workbook(BytesIO(content))
    for sheet in workbook:
        for row in sheet:
            for cell in row:
                assert cell.data_type != "f" and not cell.hyperlink
                assert "PRIVATE_" not in str(cell.value)
    client = _records(workbook["Клиенты"])[1]
    assert client["Telegram ID"] == str(uid)
    assert client["Цена за 3 мес., ₽"] == client["Персональная цена, ₽"] == 375
    assert client["Тикетов за текущий месяц"] == 2
    assert client["Ссылка настроена"] == "Да" and client["Срок автонапоминания"] == "За 1 день"
    purchase, manual, orphan = _records(workbook["Заявки"])
    assert purchase["Сумма, ₽"] == 500 and purchase["Срок, мес."] == 2
    assert purchase["Индивидуальные условия"] == purchase["Точная дата задана"] == "Да"
    assert purchase["Активирована до"] == purchase["Оплата подтверждена"] == now.replace(tzinfo=None)
    assert purchase["Целевая дата"] != purchase["Активирована до"]
    assert purchase["Комментарий"] == "'+cmd"
    assert manual["Тип"] == "Создание аккаунта RemnaWave" and manual["Статус"] == "Ожидает активации"
    assert manual["Имя в операции RemnaWave"] == "Old_Name"
    assert manual["Попыток RemnaWave"] == 0 and manual["Конфликт RemnaWave (код)"] == "username_taken"
    assert orphan["ID заявки"] == 3 and orphan["Telegram ID"] == 99
    assert orphan["Оплата подтверждена"] == now.replace(tzinfo=None)
    decision, reminder = _records(workbook["Последние действия"])
    assert decision["Сотрудник, ID"] == 3 and decision["Подпись"] == "Инженер"
    assert reminder["Сотрудник, ID"] == 5 and reminder["Действие"] == "Ручное напоминание"
    reserved, linked = _records(workbook["RemnaWave"])
    assert reserved["Зарезервированное имя"] == "Future_User"
    assert linked["ID RemnaWave"] == 54 and linked["Аккаунт подписки"] == "Example_User"
    assert linked["Расхождение (код)"] == "telegram_conflict"
    assert linked["Трафик, байт"] == linked["Устройств"] == 0
    assert linked["Лимит HWID"] == "без лимита"


@pytest.mark.asyncio
async def test_registration_during_captcha_read_is_included_in_next_export(captcha_storage, monkeypatch) -> None:
    await storage.upsert_user_meta(1, _admin(1, admin_level="owner"))

    async def read_then_register():
        passes = await storage.captcha_passes_snapshot()
        await _verify(42)
        await storage.upsert_user_meta(42, _user(42, access_state="pending"))
        return passes

    with monkeypatch.context() as patch:
        patch.setattr(export_handlers, "captcha_passes_snapshot", read_then_register)
        update, context = _update()
        await export_handlers.export_clients_xlsx_cb(update, context)
        sent = context.bot.send_document.await_args.kwargs
        book = load_workbook(BytesIO(sent["document"].input_file_content))
        assert [row["Telegram ID"] for row in _records(book["Клиенты"])] == [1]

    update, context = _update()
    await export_handlers.export_clients_xlsx_cb(update, context)
    sent = context.bot.send_document.await_args.kwargs
    book = load_workbook(BytesIO(sent["document"].input_file_content))
    pending = _records(book["Клиенты"])[1]
    assert pending["Telegram ID"] == 42 and pending["Статус доступа"] == "Ожидает решения"
    assert pending["Cloudflare Turnstile"] == "✅ Пройдена"


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
async def test_missing_captcha_table_differs_from_read_failure(isolated_storage, monkeypatch, failed) -> None:
    await storage.upsert_user_meta(1, _admin(1, admin_level="owner"))
    if failed:
        monkeypatch.setattr(export_handlers, "captcha_passes_snapshot", AsyncMock(side_effect=PersistenceError))
    update, context = _update()
    await export_handlers.export_clients_xlsx_cb(update, context)
    sent = context.bot.send_document.await_args.kwargs
    workbook = load_workbook(BytesIO(sent["document"].input_file_content))
    result = _records(workbook["Клиенты"])[0]
    assert result["Cloudflare Turnstile"] == ("Статус недоступен" if failed else "Нет подтверждения")
    assert ("Turnstile" in sent["caption"]) == failed
    assert _records(workbook["Заявки"]) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["admin", "user", "group", "logged_out", "revoked"])
async def test_only_active_owner_receives_private_export(isolated_storage, monkeypatch, case) -> None:
    actor = _admin(1, admin_level="owner")
    if case == "admin":
        actor = _admin(1)
    if case == "user":
        actor = _user(1)
    if case == "logged_out":
        actor["access_state"] = "logged_out"
    await storage.upsert_user_meta(1, actor)
    update, context = _update()
    if case == "group":
        update.effective_chat.type = ChatType.GROUP
    if case == "revoked":

        async def revoke_during_build(build, *args, **kwargs):
            result = build(*args, **kwargs)
            await storage.upsert_user_meta(1, _admin(1))
            return result

        monkeypatch.setattr(export_handlers, "asyncio", SimpleNamespace(to_thread=revoke_during_build))
    await export_handlers.export_clients_xlsx_cb(update, context)
    context.bot.send_document.assert_not_awaited()
    assert storage.audit_log_snapshot() == []
