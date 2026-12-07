from __future__ import annotations

import httpx
import pytest
from pydantic import ValidationError

from app import storage
from app.config import SETTINGS
from app.config.remnawave import RemnaWaveTemplate
from app.remnawave.account_state import RESERVED_USERNAME, availability
from app.remnawave.presentation import subscription_details
from tests.remnawave_support import TEMPLATE, MockPanel, configure, context, panel_user, payment, runtime, seed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limit_field", "label"),
    [
        pytest.param({}, "по настройкам панели (глобальный лимит 4)", id="omitted"),
        pytest.param({"hwid_device_limit": None}, "по настройкам панели (глобальный лимит 4)", id="null"),
        pytest.param({"hwid_device_limit": 0}, "без лимита", id="disabled"),
        pytest.param({"hwid_device_limit": 9}, "9", id="individual"),
    ],
)
async def test_hwid_template_controls_create_only(isolated_storage, monkeypatch, limit_field, label):
    configure(monkeypatch)
    template = RemnaWaveTemplate.model_validate({**TEMPLATE.model_dump(exclude={"hwid_device_limit"}), **limit_field})
    monkeypatch.setattr(SETTINGS, "REMNAWAVE_TEMPLATE", template)
    await seed(**{RESERVED_USERNAME: "Ivan_Chernov_2"})
    panel = MockPanel()
    panel.hwid_settings = {"enabled": True, "fallbackDeviceLimit": 4}
    bot = runtime(panel)
    try:
        await bot.start()
        request = await payment()
        await bot.queue_job(context())
        assert storage.service_requests_snapshot()[str(request)]["status"] == "approved"
        [(method, payload)] = panel.writes
        assert method == "POST"
        expected = limit_field.get("hwid_device_limit")
        if expected is None:
            assert "hwidDeviceLimit" not in payload
        else:
            assert payload["hwidDeviceLimit"] == expected

        await bot.sync_job(context())
        current = storage.get_user_meta_copy(42)
        assert current["remnawave_cache"]["hwid_limit"] == expected
        assert f"лимит: <b>{label}</b>" in "\n".join(subscription_details(current))
        assert len(panel.writes) == 1

        renewal = await payment(kind="renewal")
        await bot.queue_job(context())
        assert storage.service_requests_snapshot()[str(renewal)]["status"] == "approved"
        assert panel.writes[1][0] == "PATCH" and set(panel.writes[1][1]) == {"id", "expireAt"}
        assert panel.users[1]["hwidDeviceLimit"] == expected
    finally:
        await bot.close()


@pytest.mark.parametrize("invalid", [-1, 2**31, True, 2.5, "3"])
def test_hwid_template_rejects_invalid_values(invalid):
    with pytest.raises(ValidationError, match="hwid_device_limit"):
        RemnaWaveTemplate.model_validate({**TEMPLATE.model_dump(), "hwid_device_limit": invalid})


@pytest.mark.asyncio
async def test_global_hwid_is_refreshed_once_per_sync_without_account_writes(isolated_storage, monkeypatch):
    configure(monkeypatch)
    await seed()
    await storage.upsert_user_meta(43, {"user_id": 43})
    panel = MockPanel(
        panel_user() | {"hwidDeviceLimit": None},
        panel_user(20, 43, name="second_user", short="OtherHwidToken") | {"hwidDeviceLimit": None},
    )
    panel.hwid_settings = {"enabled": True, "fallbackDeviceLimit": 5}
    bot = runtime(panel)
    try:
        await bot.start()
        await bot.migration.bind(1, 42, 19, None)
        await bot.migration.bind(1, 43, 20, None)
        await bot.queue_job(context())
        assert panel.calls.count(("GET", "/api/subscription-settings", {})) == 1
        for uid in (42, 43):
            assert "глобальный лимит 5" in "\n".join(subscription_details(storage.get_user_meta_copy(uid)))
        revision = storage.storage_revision()
        panel.hwid_settings = {"enabled": True, "fallbackDeviceLimit": 0}
        await bot.sync_job(context())
        assert panel.calls.count(("GET", "/api/subscription-settings", {})) == 2
        assert storage.storage_revision() == revision
        assert "глобальный лимит 0" in "\n".join(subscription_details(storage.get_user_meta_copy(42)))

        panel.hwid_settings = {"enabled": False, "fallbackDeviceLimit": 8}
        await bot.sync_job(context())
        details = "\n".join(subscription_details(storage.get_user_meta_copy(42)))
        assert "глобальная проверка HWID выключена" in details
        assert panel.writes == []
    finally:
        await bot.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [403, 200], ids=["missing_scope", "invalid_settings"])
async def test_optional_global_limit_read_keeps_sync_and_renewals_available(isolated_storage, monkeypatch, response):
    configure(monkeypatch)
    await seed()
    panel = MockPanel(panel_user() | {"hwidDeviceLimit": None})
    panel.hwid_settings = {"enabled": True, "fallbackDeviceLimit": 4}
    bot = runtime(panel)
    try:
        await bot.start()
        await bot.migration.bind(1, 42, 19, None)
        await bot.queue_job(context())
        assert "глобальный лимит 4" in "\n".join(subscription_details(storage.get_user_meta_copy(42)))

        def settings_failure(request):
            if request.url.path == "/api/subscription-settings":
                return httpx.Response(response, json={"response": {"hwidSettings": {"enabled": True}}})
            return None

        panel.before = settings_failure
        await bot.sync_job(context())
        assert availability.is_fresh()
        details = "\n".join(subscription_details(storage.get_user_meta_copy(42)))
        assert "лимит: <b>по настройкам панели</b>" in details
        renewal = await payment(kind="renewal")
        await bot.queue_job(context())
        assert storage.service_requests_snapshot()[str(renewal)]["status"] == "approved"
        assert panel.users[19]["hwidDeviceLimit"] is None
    finally:
        await bot.close()
