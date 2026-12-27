"""Join local active maintenance to the current token-visible inventory."""

from __future__ import annotations

from dataclasses import dataclass

from ...bot.ui import clip_text
from ...maintenance.policy import MAINT_SCOPE_ALL, scope_is_current
from ...runtime.dates import parse_iso_datetime
from ...storage import get_active_maintenance
from ..zabbix import Host


@dataclass(frozen=True)
class Work:
    host_id: str
    label: str
    urgent: bool
    estimate: str

    def covers(self, host_id: str) -> bool:
        return not self.host_id or self.host_id == host_id

    @property
    def mark(self) -> str:
        return "🚨 🛠" if self.urgent else "🛠"

    def summary(self, label: str = "") -> str:
        title = "Срочные технические работы" if self.urgent else "Технические работы"
        return f"{self.mark} {label or self.label} · {title}\n⏳ {self.estimate}"


def current_work(hosts: tuple[Host, ...] | None = None) -> Work | None:
    record = get_active_maintenance()
    if not record or not scope_is_current(record):
        return None
    scope = str(record.get("scope") or MAINT_SCOPE_ALL).strip().lower() or MAINT_SCOPE_ALL
    host_id = "" if scope == MAINT_SCOPE_ALL else scope[1:]
    label = "Все серверы"
    if host_id:
        if hosts is None:
            label = clip_text(str(record.get("scope_label") or "Отдельный сервер"), 120)
        else:
            match = next((host for host in hosts if host.id == host_id), None)
            if not match:
                return None
            label = clip_text(" ".join(match.name.split()), 120)
    deadline = parse_iso_datetime(record.get("expected_end"))
    estimate = f"Плановое окончание — {deadline:%d.%m.%Y %H:%M %Z}" if deadline else "Срок окончания уточняется"
    return Work(host_id, label, record.get("urgency") == "urgent", estimate)
