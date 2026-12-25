"""Validated, detached changes for an already checked runtime snapshot."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .schema import validate_store_data
from .sqlite_schema import INDEXED_STORES


@dataclass
class StorePatch:
    rows: dict[str, Any] = field(default_factory=dict)
    removed: set[str] = field(default_factory=set)
    next_id: int | None = None

    def validate(self, name: str) -> None:
        data = {"items": self.rows, "next_id": self.next_id} if name in INDEXED_STORES else self.rows
        validate_store_data(name, 1, data)

    def merge(self, name: str, previous: Any) -> dict[str, Any]:
        result = dict(previous["items"] if name in INDEXED_STORES else previous)
        for key in self.removed:
            result.pop(key, None)
        result.update(self.rows)
        if name in INDEXED_STORES:
            return {"items": result, "next_id": self.next_id}
        return result


@dataclass
class AuditAppend:
    entries: list[dict[str, Any]]

    def validate(self, name: str) -> None:
        validate_store_data(name, 1, self.entries)

    def merge(self, name: str, previous: Any) -> list[dict[str, Any]]:
        return [*previous, *self.entries][-2000:]
