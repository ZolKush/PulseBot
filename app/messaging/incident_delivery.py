"""Serialize opening receipts with the manual incident close operation."""

import asyncio
import hashlib
from typing import Any
from weakref import WeakValueDictionary

from ..config import ZABBIX_API_URL
from ..storage import get_incident_copy

_locks: WeakValueDictionary[tuple[asyncio.AbstractEventLoop, str], asyncio.Lock] = WeakValueDictionary()


def incident_delivery_lock(key: str) -> asyncio.Lock:
    """Keep the per-incident lock only while sends or confirmations reference it."""
    return _locks.setdefault((asyncio.get_running_loop(), key), asyncio.Lock())


def endpoint_key() -> str:
    return hashlib.sha256(ZABBIX_API_URL.encode()).hexdigest()


def current_notice(kind: str, details: dict[str, Any]) -> bool:
    if details.get("endpoint") != endpoint_key():
        return False
    if kind == "incident_close":
        return True
    row = get_incident_copy(str(details.get("incident")))
    if not row or row.get("endpoint") != details["endpoint"]:
        return False
    if kind == "incident_offer":
        return row.get("state") == "proposed" and row.get("eligible", False)
    if kind == "incident_recovery":
        return row.get("state") == "recovery_pending" and not row.get("recurring")
    return row.get("state") == "announced"
