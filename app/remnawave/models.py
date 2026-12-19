"""Allowlisted projection of the RemnaWave REST contract."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Literal, TypedDict
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from typing_extensions import NotRequired

from ..config.remnawave import TrafficStrategy

PanelStatus = Literal["ACTIVE", "DISABLED", "LIMITED", "EXPIRED"]
MAX_API_INTEGER = 2**53 - 1
USERNAME_PATTERN = r"^[A-Za-z0-9_-]{3,36}$"
SHORT_UUID_PATTERN = r"^[A-Za-z0-9_-]{1,128}$"
_SUBSCRIPTION_FORMATS = frozenset({"stash", "singbox", "mihomo", "json", "v2ray-json", "clash"})


def utc_datetime(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("invalid ISO datetime")
    # Python 3.10 needs an explicit offset for the panel's UTC timestamps.
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("ISO datetime must include offset")
    return parsed.astimezone(timezone.utc)


def utc_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def short_id_from_url(value: object, *, allow_format_suffix: bool = True) -> str | None:
    """Canonical links end in shortUuid. The public /api/sub route also accepts a client format."""
    if (
        not isinstance(value, str)
        or not value
        or "\\" in value
        or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        return None
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme not in {"https", "http"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port == 0
        ):
            return None
        parts = parsed.path.rstrip("/").split("/")
        if allow_format_suffix and parts[:3] == ["", "api", "sub"]:
            if len(parts) == 5 and parts[4] in _SUBSCRIPTION_FORMATS:
                parts = parts[:4]
            elif len(parts) != 4:
                return None
        candidate = unquote(parts[-1])
        return candidate if re.fullmatch(SHORT_UUID_PATTERN, candidate) else None
    except ValueError:
        return None


class APIModel(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, hide_input_in_errors=True, extra="ignore")


class UserTraffic(APIModel):
    used_traffic: int = Field(alias="usedTrafficBytes", ge=0)


class PanelUser(APIModel):
    id: int = Field(gt=0, le=MAX_API_INTEGER)
    username: str = Field(pattern=USERNAME_PATTERN)
    short_uuid: str = Field(alias="shortUuid", pattern=SHORT_UUID_PATTERN)
    subscription_url: str = Field(alias="subscriptionUrl", min_length=1, max_length=8192, repr=False)
    expires_at: datetime = Field(alias="expireAt")
    created_at: datetime = Field(alias="createdAt")
    updated_at: datetime = Field(alias="updatedAt")
    status: PanelStatus
    telegram_id: int | None = Field(alias="telegramId", ge=0, le=MAX_API_INTEGER, repr=False)
    traffic_limit: int = Field(alias="trafficLimitBytes", ge=0)
    traffic_strategy: TrafficStrategy = Field(alias="trafficLimitStrategy")
    traffic: UserTraffic = Field(alias="userTraffic")
    hwid_limit: int | None = Field(alias="hwidDeviceLimit", ge=0)

    @field_validator("expires_at", "created_at", "updated_at", mode="before")
    @classmethod
    def _parse_dates(cls, value: object) -> datetime:
        return utc_datetime(value)

    @model_validator(mode="after")
    def _validate_link(self) -> PanelUser:
        if short_id_from_url(self.subscription_url, allow_format_suffix=False) != self.short_uuid:
            raise ValueError("invalid subscription URL")
        return self


class UsersPage(APIModel):
    users: list[PanelUser]
    next_cursor: str | None = Field(alias="nextCursor", pattern=r"^[1-9][0-9]{0,15}$")
    has_more: bool = Field(alias="hasMore")


class DeviceTotal(APIModel):
    total: int = Field(ge=0)


class HwidSettings(APIModel):
    enabled: bool
    fallback_device_limit: int = Field(alias="fallbackDeviceLimit", ge=0)


class SubscriptionSettings(APIModel):
    hwid_settings: HwidSettings | None = Field(alias="hwidSettings")


class CreateUser(TypedDict):
    username: str
    telegramId: int
    expireAt: str
    trafficLimitBytes: int
    trafficLimitStrategy: TrafficStrategy
    hwidDeviceLimit: NotRequired[int]
    activeInternalSquads: list[str]
    externalSquadUuid: str | None
