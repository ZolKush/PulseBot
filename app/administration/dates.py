from ..runtime.dates import parse_iso_datetime


def datetime_text(value: object) -> str:
    parsed = parse_iso_datetime(value)
    return parsed.strftime("%d.%m.%Y %H:%M") if parsed else "-"
