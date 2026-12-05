from __future__ import annotations

from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import HttpUrl, ValidationError, ValidationInfo, field_validator, model_validator

from .json_files import JsonConfigError, load_json_object
from .schema_fields import SettingsFields


class AppSettings(SettingsFields):
    @field_validator("REMNAWAVE_BASE_URL")
    @classmethod
    def _validate_remnawave_url(cls, value: str) -> str:
        if not value:
            return value
        try:
            parsed = urlsplit(value)
            port = parsed.port
        except ValueError:
            raise ValueError("REMNAWAVE_BASE_URL содержит некорректный адрес") from None
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or port == 0
            or parsed.path not in {"", "/"}
            or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
            or any(char in value for char in "?#\\")
        ):
            raise ValueError("REMNAWAVE_BASE_URL должен быть HTTPS origin")
        return str(HttpUrl(value)).rstrip("/")

    @model_validator(mode="after")
    def _validate_remnawave_settings(self) -> AppSettings:
        if self.REMNAWAVE_ENABLED and not (self.REMNAWAVE_BASE_URL and self.REMNAWAVE_TEMPLATE):
            raise ValueError("Для REMNAWAVE_ENABLED задайте REMNAWAVE_BASE_URL и REMNAWAVE_TEMPLATE")
        if self.REMNAWAVE_WEBHOOK_ENABLED and not self.REMNAWAVE_ENABLED:
            raise ValueError("Для REMNAWAVE_WEBHOOK_ENABLED включите REMNAWAVE_ENABLED")
        if self.REMNAWAVE_WEBHOOK_ENABLED and self.CAPTCHA_ENABLED and self.REMNAWAVE_WEBHOOK_PORT == self.CAPTCHA_PORT:
            raise ValueError("Для RemnaWave и CAPTCHA требуются разные порты")
        return self

    @field_validator("CAPTCHA_URL")
    @classmethod
    def _validate_captcha_url(cls, value: str) -> str:
        if not value:
            return value
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port == 0
            or parsed.path not in {"", "/"}
            or any(char in value for char in "?#\\")
            or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
        ):
            raise ValueError("CAPTCHA_URL must be a dedicated HTTPS origin")
        # Browsers serialize Origin with a lowercase ASCII host and omit :443.
        return str(HttpUrl(value)).rstrip("/")

    @field_validator("TZ")
    @classmethod
    def _validate_tz(cls, value: str) -> str:
        timezone_name = (value or "").strip() or "UTC"
        try:
            ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("unknown timezone") from exc
        return timezone_name

    @field_validator("LOG_LEVEL", mode="before")
    @classmethod
    def _normalize_log_level(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("LOG_LEVEL must be a string")
        normalized = value.strip().upper() or "INFO"
        normalized = {"WARN": "WARNING", "FATAL": "CRITICAL"}.get(normalized, normalized)
        allowed = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", "NOTSET"}
        if normalized not in allowed:
            raise ValueError("LOG_LEVEL must be one of CRITICAL, ERROR, WARNING, INFO, DEBUG, NOTSET")
        return normalized

    @field_validator("MAINT_RESTART_NOTIFY_DELAY_SEC")
    @classmethod
    def _positive_small_int(cls, value: int, info: ValidationInfo) -> int:
        normalized = int(value)
        if not 1 <= normalized <= 3600:
            raise ValueError(f"{info.field_name} must be in range 1..3600")
        return normalized

    @field_validator(
        "AUTH_FAIL_WINDOW_SEC",
        "AUTH_MAX_FAILS_IN_WINDOW",
        "AUTH_GLOBAL_MAX_FAILS_IN_WINDOW",
        "AUTH_LOCKOUT_SEC",
        "AUTH_PRUNE_INTERVAL_SEC",
        "ACCESS_REQUEST_COOLDOWN_SEC",
        "ERROR_NOTIFY_INTERVAL_SEC",
        "OUTBOX_PROCESS_INTERVAL_SEC",
        "MAINT_RESTART_REMINDER_INTERVAL_SEC",
    )
    @classmethod
    def _positive_int(cls, value: int, info: ValidationInfo) -> int:
        normalized = int(value)
        if normalized < 1:
            raise ValueError(f"{info.field_name} must be >= 1")
        return normalized

    @field_validator("NAVIGATION_RETENTION_HOURS")
    @classmethod
    def _message_retention_hours(cls, value: int) -> int:
        normalized = int(value)
        if not 1 <= normalized <= 36:
            raise ValueError("NAVIGATION_RETENTION_HOURS must be in range 1..36")
        return normalized

    @field_validator("NAVIGATION_CLEANUP_INTERVAL_SEC")
    @classmethod
    def _message_cleanup_interval(cls, value: int) -> int:
        normalized = int(value)
        if not 60 <= normalized <= 3600:
            raise ValueError("NAVIGATION_CLEANUP_INTERVAL_SEC must be in range 60..3600")
        return normalized

    @field_validator(
        "DATA_DIR",
        "INSTANCE_LOCK_PATH",
        "PTB_PERSISTENCE_PATH",
        mode="before",
    )
    @classmethod
    def _normalize_path(cls, value: Any, info: ValidationInfo) -> str:
        if not isinstance(value, str):
            raise ValueError(f"{info.field_name} must be a string")
        normalized = value.strip()
        if "\x00" in normalized:
            raise ValueError(f"{info.field_name} must not contain NUL")
        if info.field_name == "DATA_DIR" and not normalized:
            raise ValueError("DATA_DIR must not be empty")
        return normalized

    @field_validator("ZABBIX_API_URL")
    @classmethod
    def _validate_zabbix_url(cls, value: str) -> str:
        if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("ZABBIX_API_URL contains whitespace or control characters")
        try:
            parsed = urlsplit(value)
            _ = parsed.port
        except ValueError:
            raise ValueError("ZABBIX_API_URL has an invalid host or port") from None
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("ZABBIX_API_URL must be an absolute HTTPS URL")
        if parsed.username is not None or parsed.password is not None or parsed.fragment or parsed.query:
            raise ValueError("ZABBIX_API_URL must not contain credentials, a query or a fragment")
        if not parsed.path.endswith("/api_jsonrpc.php"):
            raise ValueError("ZABBIX_API_URL must point to api_jsonrpc.php")
        return value


class BotConfigDocument(AppSettings):
    version: Literal[1]


def load_app_settings(path: str | Path) -> AppSettings:
    raw = load_json_object(path, field_name="BOT_CONFIG_FILE")
    # Version 1 configurations written before Turnstile remain valid.
    optional = {"CAPTCHA_ENABLED", "CAPTCHA_URL", "CAPTCHA_BIND_HOST", "CAPTCHA_PORT", "TURNSTILE_SITE_KEY"}
    optional.update(key for key in AppSettings.model_fields if key.startswith("REMNAWAVE_"))
    expected = {"version", *AppSettings.model_fields} - optional
    missing = sorted(expected - set(raw))
    if missing:
        raise JsonConfigError(f"invalid BOT_CONFIG_FILE {Path(path)}: missing keys: {', '.join(missing)}")
    try:
        document = BotConfigDocument.model_validate(raw)
    except ValidationError as exc:
        raise JsonConfigError(f"invalid BOT_CONFIG_FILE {Path(path)}: {exc}") from None
    return AppSettings.model_validate(document.model_dump(exclude={"version"}))


__all__ = ["AppSettings", "BotConfigDocument", "load_app_settings"]
