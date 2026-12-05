"""Public configuration for RemnaWave 3.x."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

TrafficStrategy = Literal["NO_RESET", "DAY", "WEEK", "MONTH", "MONTH_ROLLING"]


class RemnaWaveTemplate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True, frozen=True)

    traffic_limit_bytes: int = Field(ge=0, le=2**53 - 1)
    traffic_limit_strategy: TrafficStrategy
    hwid_device_limit: int | None = Field(default=None, ge=0, le=2**31 - 1)
    internal_squads: list[str] = Field(min_length=1)
    external_squad: str | None = None

    @model_validator(mode="after")
    def validate_squads(self) -> RemnaWaveTemplate:
        try:
            ids = [UUID(value) for value in self.internal_squads]
            if self.external_squad is not None:
                UUID(self.external_squad)
        except ValueError:
            raise ValueError("Сквады RemnaWave указываются как UUID") from None
        if len(set(ids)) != len(ids):
            raise ValueError("Сквады RemnaWave должны быть уникальны")
        return self
