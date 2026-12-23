"""Build the owner's spreadsheet from snapshots without database or Telegram I/O."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from io import BytesIO
from typing import TYPE_CHECKING, Any

from ...storage import CaptchaResult
from ...tickets.operations import monthly_ticket_counts
from .export_rows import (
    ACTION_HEADERS,
    CLIENT_HEADERS,
    PANEL_HEADERS,
    REQUEST_HEADERS,
    Record,
    Rows,
    action_rows,
    client_rows,
    panel_rows,
    request_rows,
)

if TYPE_CHECKING:
    from openpyxl.worksheet.worksheet import Worksheet

_ILLEGAL_XML_CHARACTERS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_FORMULA_PREFIXES = ("=", "+", "-", "@")


def _cell_value(value: object) -> str | int | datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    if isinstance(value, int):
        # Excel retains only 15 significant digits in numeric cells.
        return value if abs(value) < 10**15 else str(value)
    if not isinstance(value, str):
        return None
    text = _ILLEGAL_XML_CHARACTERS.sub("", value)
    return "'" + text if text.lstrip().startswith(_FORMULA_PREFIXES) else text


def _populate_sheet(worksheet: Worksheet, headers: Sequence[str], rows: Rows) -> int:
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    worksheet.append(tuple(headers))
    widths = [max(14, min(25, len(header) + 4)) for header in headers]
    alignment = Alignment(vertical="top", wrap_text=True)
    row_count = 0
    for row in rows:
        row_count += 1
        for column, (_, raw) in enumerate(zip(headers, row, strict=True), start=1):
            value = _cell_value(raw)
            if value is None or value == "":
                continue
            cell = worksheet.cell(row=row_count + 1, column=column, value=value)
            cell.alignment = alignment
            if isinstance(value, datetime):
                cell.number_format = "dd.mm.yyyy hh:mm:ss"
                width = 22
            else:
                if isinstance(value, int):
                    cell.number_format = "0"
                width = min(45, len(str(value)) + 3)
            widths[column - 1] = max(widths[column - 1], width)

    header_fill = PatternFill(fill_type="solid", fgColor="1F4E78")
    for heading in worksheet[1]:
        heading.font = Font(color="FFFFFF", bold=True)
        heading.fill = header_fill
        heading.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    worksheet.freeze_panes = "C2"
    worksheet.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{row_count + 1}"
    worksheet.row_dimensions[1].height = 36
    for index, width in enumerate(widths, start=1):
        worksheet.column_dimensions[get_column_letter(index)].width = width
    return row_count


def build_client_workbook(
    users: Mapping[str, Record],
    requests: Mapping[str, Record],
    *,
    generated_at: datetime,
    captcha_passes: Mapping[int, CaptchaResult] | None = None,
    settings: Mapping[str, Any] | None = None,
    ticket_creations: Iterable[tuple[object, object]] = (),
) -> tuple[bytes, int, int]:
    """Return XLSX bytes plus the number of users (all roles) and requests."""

    from openpyxl import Workbook

    workbook = Workbook()
    client_sheet = workbook.active
    if client_sheet is None:
        raise RuntimeError("workbook has no active worksheet")
    client_sheet.title = "Клиенты"
    profiles = sorted(
        (meta for meta in users.values() if isinstance(meta, dict)), key=lambda meta: int(meta["user_id"])
    )
    ticket_counts = monthly_ticket_counts(ticket_creations, generated_at)
    user_count = _populate_sheet(
        client_sheet, CLIENT_HEADERS, client_rows(profiles, captcha_passes, settings or {}, ticket_counts)
    )
    request_count = _populate_sheet(workbook.create_sheet("Заявки"), REQUEST_HEADERS, request_rows(requests, users))
    _populate_sheet(workbook.create_sheet("Последние действия"), ACTION_HEADERS, action_rows(profiles))
    _populate_sheet(workbook.create_sheet("RemnaWave"), PANEL_HEADERS, panel_rows(profiles))

    workbook.properties.title = "MaintBot — пользователи и заявки"
    workbook.properties.subject = f"Сформировано {generated_at.isoformat()}"
    workbook.properties.creator = "MaintBot"
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue(), user_count, request_count


def client_export_filename(generated_at: datetime) -> str:
    return f"maintbot_clients_{generated_at:%Y%m%d_%H%M%S}.xlsx"


__all__ = [
    "CLIENT_HEADERS",
    "REQUEST_HEADERS",
    "build_client_workbook",
    "client_export_filename",
]
