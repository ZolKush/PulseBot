"""Small mutable repository implementations used inside one Unit of Work."""

from __future__ import annotations

import copy
from collections.abc import Iterable, Mapping
from typing import Any


class MappingRepository:
    def __init__(self, data: Mapping[str, Any]) -> None:
        # Values belong to the immutable snapshot. Only get/export expose copies.
        self._items: Mapping[str, Any] = data
        self._private: dict[str, Any] | None = None

    def _writable(self) -> dict[str, Any]:
        if self._private is None:
            self._private = dict(self._items)
            self._items = self._private
        return self._private

    def get(self, key: str | int) -> Any | None:
        value = self._items.get(str(key))
        return copy.deepcopy(value)

    def put(self, key: str | int, value: Any) -> None:
        self._writable()[str(key)] = copy.deepcopy(value)

    def remove(self, key: str | int) -> Any | None:
        value = self._writable().pop(str(key), None)
        return copy.deepcopy(value)

    def replace(self, values: Mapping[str, Any]) -> None:
        if values != self._items:
            self._items = self._private = copy.deepcopy(dict(values))

    def changed(self, original: Any) -> bool:
        return self._items != original

    def export(self) -> dict[str, Any]:
        return copy.deepcopy(dict(self._items))


class IndexedRepository(MappingRepository):
    def __init__(self, data: Mapping[str, Any]) -> None:
        next_id = data.get("next_id")
        items = data.get("items")
        if isinstance(next_id, bool) or not isinstance(next_id, int) or next_id < 0:
            raise ValueError("indexed repository requires a non-negative next_id")
        if not isinstance(items, dict):
            raise ValueError("indexed repository requires an items object")
        super().__init__(items)
        self._next_id = next_id

    def put(self, key: str | int, value: Any) -> None:
        normalized = str(key)
        super().put(normalized, value)
        try:
            numeric = int(normalized)
        except (TypeError, ValueError):
            return
        self._next_id = max(self._next_id, numeric)

    def replace_all(self, *, next_id: int, items: Mapping[str, Any]) -> None:
        if isinstance(next_id, bool) or not isinstance(next_id, int) or next_id < 0:
            raise ValueError("indexed repository requires a non-negative next_id")
        self._next_id = next_id
        self.replace(items)

    def changed(self, original: Any) -> bool:
        return {"next_id": self._next_id, "items": self._items} != original

    def export(self) -> dict[str, Any]:
        return {"next_id": self._next_id, "items": super().export()}


class ListRepository:
    def __init__(self, data: Iterable[Any]) -> None:
        self._items = list(data)

    def replace(self, values: Iterable[Any]) -> None:
        items = list(values)
        if items != self._items:
            self._items = copy.deepcopy(items)

    def changed(self, original: Any) -> bool:
        return self._items != original

    def export(self) -> list[Any]:
        return copy.deepcopy(self._items)


__all__ = [
    "IndexedRepository",
    "ListRepository",
    "MappingRepository",
]
