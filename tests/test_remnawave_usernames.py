from __future__ import annotations

import asyncio
import sqlite3

import pytest
from telegram.ext import ConversationHandler

from app import storage
from app.access.request_handlers import ACCESS_USERNAME_INPUT, access_review_cb, access_username_text
from app.bot.application import build_application
from app.persistence.sqlite_schema import DATABASE_FILENAME
from app.remnawave.account_state import RESERVED_USERNAME
from app.remnawave.administration import Administration, OwnerAction
from app.remnawave.migration import BindingConflict
from app.remnawave.models import utc_iso
from app.remnawave.queue import OPERATION, PENDING
from app.remnawave.usernames import validate_username
from app.users.admin.operations import update_access_state
from tests.product_support import _callback_update, _user
from tests.remnawave_support import MockPanel, configure, context, future, panel_user, payment, runtime, seed

NAME = "Ivan_Chernov_2"
REPLACEMENT = "Ivan_Chernov_3"
LEGACY_NAME = "zn_8d635be2a3454c92a2c01426475be042"


def request(key: int) -> dict:
    return storage.service_requests_snapshot()[str(key)]


async def name(admin: Administration, username: str) -> str:
    nonce = admin.stage(1, OwnerAction(1, "name", 42, username=username))
    return await admin.apply_action(1, nonce)


def reply(uid: int, text: str):
    update, _ = _callback_update(uid)
    update.callback_query = None
    update.effective_message.text = text
    return update


@pytest.mark.parametrize("value", ["A_B", NAME, "A" * 34 + "_B"])
def test_accepts_panel_compatible_registration_names(value):
    assert validate_username(value) == value


@pytest.mark.parametrize(
    "value", ["A_", "А_B", "A-B", "A_B_٢", "A_B_x", "A__B", "A_B2", "A_B ", "A" * 35 + "_B", "A_B\n"]
)
def test_rejects_names_outside_registration_format(value):
    with pytest.raises(BindingConflict, match="invalid_username"):
        validate_username(value)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["access:approve:42", "users:accessapply:approve:42", "users:toggleapply:42"])
async def test_admin_registration_checks_names_before_approval(isolated_storage, monkeypatch, entry):
    configure(monkeypatch)
    await seed(access_state="pending", nickname="Кирилл", access_requested_at="2026-03-01T10:00:00+00:00")
    await storage.upsert_user_meta(43, _user(43, **{RESERVED_USERNAME: "Local_Name"}))
    await storage.upsert_user_meta(44, _user(44, subscription_name="Existing_Name", remnawave_id=80))
    panel = MockPanel(panel_user(19, None, name="Panel_Name"))
    bot = runtime(panel)
    monkeypatch.setattr("app.bot.application.configured_integration", lambda: bot)
    try:
        flow = next(
            handler
            for handler in build_application().handlers[0]
            if getattr(handler, "name", "") == "access_approval_flow"
        )
        update, ctx = _callback_update(2, entry)
        handler = flow.entry_points[0 if entry.startswith("access:") else 1]
        if entry.startswith("users:"):
            assert handler.pattern(entry)
            outcome, _ = await update_access_state(
                target_user_id=42,
                actor_id=2,
                actor_name="Admin",
                changed_at=utc_iso(future()),
                desired_state="approved",
            )
            assert outcome == "username_required"
        assert await handler.callback(update, ctx) == ACCESS_USERNAME_INPUT
        assert storage.get_user_meta_copy(42)["access_state"] == "pending"
        assert not storage.outbox_snapshot()

        text_handler = flow.states[ACCESS_USERNAME_INPUT][0].callback
        for rejected in ("Иван_Чернов", "local_name", "existing_name", "Panel_Name"):
            assert await text_handler(reply(2, rejected), ctx) == ACCESS_USERNAME_INPUT
            assert storage.get_user_meta_copy(42)["access_state"] == "pending"
        panel.offline = True
        assert await text_handler(reply(2, NAME), ctx) == ACCESS_USERNAME_INPUT
        assert not storage.outbox_snapshot()
        assert RESERVED_USERNAME not in storage.get_user_meta_copy(42)
        panel.offline = False
        assert await text_handler(reply(2, NAME), ctx) == ConversationHandler.END

        storage.initialize_storage(storage.storage_data_dir())
        meta = storage.get_user_meta_copy(42)
        assert meta["access_state"] == "approved"
        assert meta["access_reviewed_by_id"] == 2 and meta[RESERVED_USERNAME] == NAME
        assert meta["nickname"] == "Кирилл" and not meta.get("remnawave_id")
        assert not panel.writes and not storage.service_requests_snapshot()
        assert [event["kind"] for _, event in storage.outbox_snapshot()] == ["access_approved"]
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_parallel_approvals_claim_one_local_reservation(isolated_storage, monkeypatch):
    configure(monkeypatch)
    await seed(access_state="pending")
    await storage.upsert_user_meta(43, _user(43, access_state="pending"))
    panel = MockPanel()
    bot = runtime(panel)
    try:
        await bot.start()
        first, first_context = _callback_update(1, "access:approve:42")
        second, second_context = _callback_update(2, "access:approve:43")
        await access_review_cb(first, first_context, ask_username=True)
        await access_review_cb(second, second_context, ask_username=True)
        results = await asyncio.gather(
            access_username_text(reply(1, NAME), first_context, panel=bot.client),
            access_username_text(reply(2, NAME.lower()), second_context, panel=bot.client),
        )
        assert set(results) == {ACCESS_USERNAME_INPUT, ConversationHandler.END}
        assert sum(RESERVED_USERNAME in storage.get_user_meta_copy(uid) for uid in (42, 43)) == 1
        assert [event["kind"] for _, event in storage.outbox_snapshot()] == ["access_approved"]
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_stale_registration_prompt_cannot_approve_a_new_request(isolated_storage, monkeypatch):
    configure(monkeypatch)
    await seed(access_state="pending", access_requested_at="2026-03-01T10:00:00+00:00")
    bot = runtime(MockPanel())
    try:
        update, ctx = _callback_update(2, "access:approve:42")
        await access_review_cb(update, ctx, ask_username=True)
        await storage.mutate_user_meta(42, lambda meta: {**meta, "access_requested_at": "2026-03-02T10:00:00+00:00"})
        assert await access_username_text(reply(2, NAME), ctx, panel=bot.client) == ConversationHandler.END
        assert storage.get_user_meta_copy(42)["access_state"] == "pending"
        assert not storage.outbox_snapshot()
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_disabled_integration_keeps_registration_and_unban(isolated_storage, monkeypatch):
    configure(monkeypatch, enabled=False)
    await seed(access_state="pending")
    update, ctx = _callback_update(2, "access:approve:42")
    assert await access_review_cb(update, ctx) == ConversationHandler.END
    assert storage.get_user_meta_copy(42)["access_state"] == "approved"
    assert RESERVED_USERNAME not in storage.get_user_meta_copy(42)
    outcome, _ = await update_access_state(
        target_user_id=42, actor_id=2, actor_name="Admin", changed_at=utc_iso(future()), desired_state="blocked"
    )
    assert outcome == "updated"
    outcome, _ = await update_access_state(
        target_user_id=42, actor_id=2, actor_name="Admin", changed_at=utc_iso(future()), desired_state="approved"
    )
    assert outcome == "updated"
    assert RESERVED_USERNAME not in storage.get_user_meta_copy(42)


@pytest.mark.asyncio
@pytest.mark.parametrize("old_operation", [False, True])
async def test_owner_assigns_name_for_legacy_customer_without_losing_payment(
    isolated_storage, monkeypatch, old_operation
):
    configure(monkeypatch)
    await seed(nickname="Иван")
    panel = MockPanel()
    bot = runtime(panel)
    admin = Administration(bot)
    try:
        await bot.start()
        nonce = admin.stage(1, OwnerAction(1, "create", 42, end=future()))
        with pytest.raises(BindingConflict, match="username_required"):
            await admin.apply_action(1, nonce)
        key = await payment()
        if old_operation:
            await storage.update_user_data(
                lambda cfg: cfg.service_requests[str(key)][OPERATION].update(username=LEGACY_NAME)
            )
        timestamp = request(key)["payment_confirmed_at"]
        await bot.queue_job(context())
        assert request(key)[OPERATION]["conflict"] == "username_required"
        assert not panel.writes
        await name(admin, NAME)
        await name(admin, REPLACEMENT)
        assert request(key)[OPERATION]["username"] == REPLACEMENT
        assert request(key)["payment_confirmed_at"] == timestamp
        await bot.queue_job(context())
        assert request(key)["status"] == "approved"
        assert panel.writes[0][1]["username"] == REPLACEMENT
        meta = storage.get_user_meta_copy(42)
        assert meta["nickname"] == "Иван" and RESERVED_USERNAME not in meta
        assert meta["subscription_name"] == REPLACEMENT
        with pytest.raises(BindingConflict, match="existing_subscription"):
            await name(admin, "New_Name")
        assert len(panel.writes) == 1
        panel.replace(1, username="Name_From_Panel")
        await bot.sync_job(context())
        updated = storage.get_user_meta_copy(42)
        assert updated["subscription_name"] == "Name_From_Panel" and updated["nickname"] == "Иван"
        assert len(panel.writes) == 1
    finally:
        await bot.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before_worker", "last_lookup", "post_race"])
async def test_name_conflict_holds_confirmed_payment_until_owner_renames(isolated_storage, monkeypatch, when):
    configure(monkeypatch)
    await seed(**{RESERVED_USERNAME: NAME})
    panel = MockPanel()
    bot = runtime(panel)
    try:
        await bot.start()
        key = await payment()
        timestamp = request(key)["payment_confirmed_at"]
        name_reads = 0

        def occupy():
            panel.users[19] = panel_user(19, None, name=NAME)

        def race(http_request):
            nonlocal name_reads
            if http_request.url.path.endswith("/by-username/" + NAME):
                name_reads += 1
                if when == "last_lookup" and name_reads == 2:
                    occupy()
            if when == "post_race" and http_request.method == "POST" and not panel.users:
                occupy()
            return None

        if when == "before_worker":
            occupy()
        panel.before = race
        await bot.queue_job(context())
        assert request(key)["status"] == PENDING
        assert request(key)[OPERATION]["conflict"] == "username_taken" and "plan" not in request(key)[OPERATION]
        assert request(key)["payment_confirmed_at"] == timestamp
        assert not storage.get_user_meta_copy(42)["is_paid"]
        assert [event["kind"] for _, event in storage.outbox_snapshot()] == ["remnawave_operation_conflict"]
        assert len(panel.writes) == (1 if when == "post_race" else 0)

        await name(Administration(bot), REPLACEMENT)
        await bot.queue_job(context())
        assert request(key)["status"] == "approved"
        assert request(key)["payment_confirmed_at"] == timestamp
        assert panel.users[19]["username"] == NAME and panel.users[19]["telegramId"] is None
        assert panel.users[20]["username"] == REPLACEMENT
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_additive_migration_keeps_ambiguous_legacy_create_after_restart(isolated_storage, monkeypatch):
    configure(monkeypatch)
    await seed()
    panel = MockPanel()
    bot = runtime(panel)
    try:
        await bot.start()
        key = await payment()
        target = utc_iso(future())

        def mark_ambiguous(cfg):
            cfg.service_requests[str(key)][OPERATION].update(
                username=LEGACY_NAME, plan={"target": target, "base": None, "sent": True}
            )

        await storage.update_user_data(mark_ambiguous)
        with sqlite3.connect(storage.storage_data_dir() / DATABASE_FILENAME) as connection:
            connection.execute("DROP INDEX subscription_remnawave_reserved_username_idx")
    finally:
        await bot.close()

    storage.initialize_storage(storage.storage_data_dir())
    rebooted = runtime(panel)
    try:
        await rebooted.start()
        with sqlite3.connect(storage.storage_data_dir() / DATABASE_FILENAME) as connection:
            assert connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='subscription_remnawave_reserved_username_idx'"
            ).fetchone()
        assert len(list((storage.storage_data_dir() / "sqlite-backups").glob("remnawave-*.sqlite3"))) == 2
        with pytest.raises(BindingConflict, match="username_locked"):
            await name(Administration(rebooted), REPLACEMENT)
        assert request(key)[OPERATION]["username"] == LEGACY_NAME
        assert request(key)[OPERATION]["plan"]["sent"]
        panel.users[19] = panel_user(19, 42, name=LEGACY_NAME)
        panel.users[19]["expireAt"] = target
        await rebooted.queue_job(context())
        assert request(key)["status"] == "approved"
        assert storage.get_user_meta_copy(42)["subscription_name"] == LEGACY_NAME
        assert not panel.writes
    finally:
        await rebooted.close()
