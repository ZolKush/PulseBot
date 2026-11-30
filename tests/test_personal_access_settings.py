from __future__ import annotations

import pytest
from telegram.ext import ConversationHandler

from app import storage
from app.persistence.sqlite_backend import SQLiteBackend
from app.subscriptions.requests import state
from app.subscriptions.requests.access_settings import change_access_setting
from app.subscriptions.requests.confirmation import product_confirm_cb
from app.subscriptions.requests.flow_cleanup import product_cancel
from app.subscriptions.requests.input_processing import product_text_input
from app.subscriptions.requests.input_start import product_input_start_cb
from app.subscriptions.requests.management import product_manage_user_cb
from tests.product_support import _admin, _callback_names, _callback_update, _user


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value", "label", "store", "audit"),
    [
        ("personal_price_rub", 450, "450 ₽ / 3 месяца", "subscriptions.accounts", "personal_price_changed"),
        ("monthly_ticket_limit", 4, "Лимит тикетов в месяц: <b>4</b>", "access.grants", "monthly_ticket_limit_changed"),
    ],
)
async def test_owner_sets_and_resets_personal_access_setting(
    field: str, value: int, label: str, store: str, audit: str, isolated_storage: None
) -> None:
    await storage.upsert_user_meta(1, _admin(1, admin_level="owner"))
    await storage.upsert_user_meta(2, _user(2))
    access, access_context = _callback_update(1, "product:manage:2")
    await product_manage_user_cb(access, access_context)
    callback = f"product:input:{field}:2"
    assert callback in _callback_names(access.callback_query.edit_message_text.call_args.kwargs["reply_markup"])

    start, context = _callback_update(1, callback)
    assert await product_input_start_cb(start, context) == state.PRODUCT_INPUT
    start.callback_query = None
    start.effective_message.text = "1.5"
    assert await product_text_input(start, context) == state.PRODUCT_INPUT
    start.effective_message.text = str(value)
    assert await product_text_input(start, context) == state.PRODUCT_CONFIRM
    assert storage.get_user_meta_copy(2)[field] is None
    confirm, _ = _callback_update(1, "product:confirm:apply")
    assert await product_confirm_cb(confirm, context) == ConversationHandler.END
    assert storage.get_user_meta_copy(2)[field] == value
    assert storage.audit_log_snapshot()[-1]["action"] == audit
    assert storage.audit_log_snapshot()[-1]["details"] == {"old": None, "new": value}
    persisted = SQLiteBackend(storage.storage_data_dir()).snapshot()
    assert persisted.data(store)["2"][field] == value
    await product_manage_user_cb(access, access_context)
    assert label in access.callback_query.edit_message_text.call_args.args[0]

    reset, context = _callback_update(1, callback)
    assert await product_input_start_cb(reset, context) == state.PRODUCT_INPUT
    reset.callback_query = None
    reset.effective_message.text = "0"
    assert await product_text_input(reset, context) == state.PRODUCT_CONFIRM
    cancel, _ = _callback_update(1, "product:cancel")
    assert await product_cancel(cancel, context) == ConversationHandler.END
    assert storage.get_user_meta_copy(2)[field] == value

    reset, context = _callback_update(1, callback)
    await product_input_start_cb(reset, context)
    reset.callback_query = None
    reset.effective_message.text = "0"
    assert await product_text_input(reset, context) == state.PRODUCT_CONFIRM
    assert await product_confirm_cb(confirm, context) == ConversationHandler.END
    assert storage.get_user_meta_copy(2)[field] is None
    assert storage.audit_log_snapshot()[-1]["details"] == {"old": value, "new": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["personal_price_rub", "monthly_ticket_limit"])
async def test_staff_cannot_edit_or_confirm_access_setting(field: str, isolated_storage: None) -> None:
    await storage.upsert_user_meta(1, _admin(1))
    await storage.upsert_user_meta(2, _user(2))
    callback = f"product:input:{field}:2"
    access, context = _callback_update(1, "product:manage:2")
    await product_manage_user_cb(access, context)
    assert callback not in _callback_names(access.callback_query.edit_message_text.call_args.kwargs["reply_markup"])
    start, context = _callback_update(1, callback)
    assert await product_input_start_cb(start, context) == ConversationHandler.END
    assert "руководителю" in start.callback_query.answer.call_args.args[0]

    context.user_data[state.CTX_PENDING] = {"kind": field, "target_uid": 2, "value": 10}
    confirm, _ = _callback_update(1, "product:confirm:apply")
    assert await product_confirm_cb(confirm, context) == ConversationHandler.END
    assert storage.get_user_meta_copy(2)[field] is None
    assert not storage.audit_log_snapshot()


def test_access_setting_transaction_checks_active_owner_and_current_target_role() -> None:
    config = storage.UserData(authorized_users={"1": _admin(1, admin_level="owner"), "2": _admin(2)})
    assert (
        change_access_setting(config, actor_id=1, user_id=2, setting="monthly_ticket_limit", value=4)
        == "target_unavailable"
    )
    config.authorized_users["1"]["access_state"] = "blocked"
    assert change_access_setting(config, actor_id=1, user_id=2, setting="personal_price_rub", value=4) == "forbidden"
    assert not config.audit_log


@pytest.mark.parametrize("value", [None, 0, -1, True, 2.5, "2.5", "9" * 100])
def test_monthly_ticket_limit_defaults_to_unlimited_for_invalid_values(value: object) -> None:
    assert _user(2, monthly_ticket_limit=value)["monthly_ticket_limit"] is None
