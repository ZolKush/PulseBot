"""Safe frame coordinates shared by process logs and Telegram diagnostics."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from types import TracebackType

_ROOT = Path(__file__).resolve().parents[1]
_SECTIONS = {
    "access": "Access",
    "administration": "Administration",
    "bot": "Telegram",
    "captcha": "CAPTCHA",
    "config": "Config",
    "maintenance": "Maintenance",
    "messaging": "Outbox",
    "monitoring": "Zabbix",
    "persistence": "Storage",
    "remnawave": "RemnaWave",
    "subscriptions": "Subscriptions",
    "tickets": "Tickets",
    "users": "Users",
}
_SPECIAL = {
    "job_queue.py": "Scheduler",
    "conversations.py": "Navigation",
    "message_cleanup.py": "Navigation",
    "review_navigation.py": "Navigation",
    "storage.py": "Storage",
    "config_check.py": "Config",
    "http_listener.py": "HTTP",
    "incident_handlers.py": "Incidents",
    "incidents.py": "Incidents",
    "incident_delivery.py": "Incidents",
}


def section_for(path: str) -> str:
    parts = Path(path).parts
    if not parts:
        return "Core"
    if parts[-2:] == ("bot", "jobs.py"):
        return "Scheduler"
    return _SPECIAL.get(parts[-1], _SECTIONS.get(parts[0], "Core"))


def app_path(filename: str) -> str:
    try:
        return Path(filename).relative_to(_ROOT).as_posix()
    except ValueError:
        return ""


def exception_name(error: object) -> str:
    name = type(error).__name__
    return name if re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,79}", name) else "Exception"


def causes(error: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    while id(error) not in seen and len(seen) < 10:
        seen.add(id(error))
        yield error
        parent = error.__cause__
        if parent is None and not error.__suppress_context__:
            parent = error.__context__
        if parent is None:
            break
        error = parent


def frames(tb: TracebackType | None) -> Iterator[tuple[str, int, str]]:
    while tb is not None:
        code = tb.tb_frame.f_code
        yield code.co_filename, tb.tb_lineno, code.co_name
        tb = tb.tb_next


def safe_trace(error: BaseException, traceback: TracebackType | None) -> str:
    """Never format exception arguments, source lines, frame locals or absolute paths."""
    chain = []
    for cause in causes(error):
        tb = traceback if cause is error else cause.__traceback__
        stack = [f"{app_path(filename) or Path(filename).name}:{line} ({name})" for filename, line, name in frames(tb)]
        chain.append(" -> ".join([*stack[-40:], f"{exception_name(cause)} [REDACTED]"]))
    return " -> caused by ".join(chain)
