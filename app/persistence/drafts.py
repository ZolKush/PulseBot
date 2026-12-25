"""Isolate callback mutations without copying untouched profiles, histories or events."""

from __future__ import annotations

import copy
from collections.abc import Iterator, Mapping, MutableMapping, MutableSequence
from typing import Any, overload

from .aggregates import ImportantData, UserData

Record = dict[str, Any]


class Records(MutableMapping[str, Record]):
    """All values escaping to the callback are private, including nested containers."""

    def __init__(self, base: Mapping[str, Record]) -> None:
        self._rows = dict(base)
        self._touched: dict[str, None] = {}

    def __getitem__(self, key: str) -> Record:
        if key not in self._touched:
            self[key] = copy.deepcopy(self._rows[key])
        return self._rows[key]

    def __setitem__(self, key: str, value: Record) -> None:
        self._rows[key] = value
        self._touched[key] = None

    def __delitem__(self, key: str) -> None:
        del self._rows[key]
        self._touched[key] = None

    def __iter__(self) -> Iterator[str]:
        return iter(self._rows)

    def __len__(self) -> int:
        return len(self._rows)

    def __contains__(self, key: object) -> bool:
        return key in self._rows

    def changed(self, base: Mapping[str, Record]) -> list[str]:
        return [key for key in self._touched if key not in base or self._rows.get(key) != base[key]]


def matching_records(rows: Mapping[str, Record], field: str, value: str | int) -> Iterator[tuple[str, Record]]:
    """Inspect one scalar without exposing shared records or copying non-matches."""
    source = rows._rows if isinstance(rows, Records) else rows
    for key, record in source.items():
        if isinstance(record, dict) and str(record.get(field)) == str(value):
            yield key, rows[key]


def changed_keys(rows: Mapping[str, Record], base: Mapping[str, Record]) -> list[str]:
    if isinstance(rows, Records):
        return rows.changed(base)
    # A bulk callback may replace an entire mapping.
    return [k for k in base if k not in rows] + [k for k, v in rows.items() if k not in base or v != base[k]]


class AuditDraft(MutableSequence[Record]):
    """Appending is the common path. Arbitrary access materializes a private list."""

    def __init__(self, base: MutableSequence[Record]) -> None:
        self._base = base
        self.additions: list[Record] = []
        self._full: list[Record] | None = None

    @property
    def append_only(self) -> bool:
        return self._full is None

    def _values(self) -> list[Record]:
        if self._full is None:
            self._full = copy.deepcopy([*self._base, *self.additions][-2000:])
        return self._full

    def __len__(self) -> int:
        return len(self._full) if self._full is not None else min(2000, len(self._base) + len(self.additions))

    def __getitem__(self, index: Any) -> Any:
        return self._values()[index]

    def __setitem__(self, index: Any, value: Any) -> None:
        self._values()[index] = value

    def __delitem__(self, index: Any) -> None:
        del self._values()[index]

    def insert(self, index: int, value: Record) -> None:
        self._values().insert(index, value)

    def append(self, value: Record) -> None:
        if self._full is None:
            self.additions.append(value)
        else:
            self._full.append(value)


@overload
def draft(previous: UserData) -> UserData: ...
@overload
def draft(previous: ImportantData) -> ImportantData: ...


def draft(previous: UserData | ImportantData) -> UserData | ImportantData:
    if isinstance(previous, UserData):
        return UserData(
            authorized_users=Records(previous.authorized_users),
            service_requests=Records(previous.service_requests),
            request_seq=previous.request_seq,
            outbox=Records(previous.outbox),
            product_settings=copy.deepcopy(previous.product_settings),
            audit_log=AuditDraft(previous.audit_log),
        )
    return ImportantData(
        tickets=Records(previous.tickets),
        tickets_seq=previous.tickets_seq,
        outbox=Records(previous.outbox),
        maintenance=copy.deepcopy(previous.maintenance),
        scheduled_maintenance=copy.deepcopy(previous.scheduled_maintenance),
        zabbix_alerts=copy.deepcopy(previous.zabbix_alerts),
    )
