"""Names selected by ZeroNet staff for future RemnaWave accounts."""

from __future__ import annotations

import re

from .client import PanelClient
from .migration import BindingConflict

USERNAME_FORMAT = "Введите имя аккаунта RemnaWave в формате Name_Surname или Name_Surname_2 (от 3 до 36 символов)."
USERNAME_TAKEN = "Это имя уже занято. Введите другое имя."


def validate_username(username: str) -> str:
    if not 3 <= len(username) <= 36 or not re.fullmatch(r"[A-Za-z]+_[A-Za-z]+(?:_[0-9]+)?", username):
        raise BindingConflict("invalid_username")
    return username


async def check_panel_username(client: PanelClient, username: str) -> None:
    if await client.by_username(username) is not None:
        raise BindingConflict("username_taken")
