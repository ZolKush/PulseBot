from __future__ import annotations

from datetime import datetime

from ..config import TZ


def parse_input_datetime(value: str, *, seconds: bool = False) -> datetime | None:
    try:
        parsed = datetime.strptime(value.strip(), "%d.%m.%Y %H:%M:%S" if seconds else "%d.%m.%Y %H:%M")
    except ValueError:
        return None
    return parsed.replace(tzinfo=TZ)


def parse_iso_datetime(value: object) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
        return parsed.replace(tzinfo=TZ) if parsed.tzinfo is None else parsed.astimezone(TZ)
    except (ValueError, OverflowError):
        return None
