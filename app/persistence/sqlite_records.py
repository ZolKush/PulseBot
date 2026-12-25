"""Convert repository projections to individual SQLite entity rows.

Interpolated SQL identifiers are fixed schema constants; values use bindings.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from typing import Any

from .errors import SchemaError
from .io import decode_json
from .layout import ZABBIX_ALERTS_KEY
from .patches import AuditAppend, StorePatch
from .sqlite_schema import DOCUMENT_TABLES, INDEX_FIELDS, INDEXED_STORES, MAPPING_TABLES


def _encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


def _decode(value: str) -> Any:
    return decode_json(value, source="SQLite payload")


def read_zabbix_alerts(connection: sqlite3.Connection) -> dict[str, Any]:
    row = connection.execute(
        "SELECT payload FROM node_status_cache WHERE record_key=?", (ZABBIX_ALERTS_KEY,)
    ).fetchone()
    return {} if row is None else {ZABBIX_ALERTS_KEY: _decode(row[0])}


def write_zabbix_alerts(connection: sqlite3.Connection, data: dict[str, Any]) -> None:
    # A full mapping sync would delete unrelated pre-Zabbix records.
    if data.keys() - {ZABBIX_ALERTS_KEY}:
        raise SchemaError("unexpected key in Zabbix alert state")
    if not data:
        connection.execute("DELETE FROM node_status_cache WHERE record_key=?", (ZABBIX_ALERTS_KEY,))
        return
    connection.execute(
        "INSERT INTO node_status_cache(record_key, payload) VALUES (?, ?) "
        "ON CONFLICT(record_key) DO UPDATE SET payload=excluded.payload",
        (ZABBIX_ALERTS_KEY, _encode(data[ZABBIX_ALERTS_KEY])),
    )


def read_store(connection: sqlite3.Connection, name: str, next_id: int | None) -> Any:
    if name == "audit.events":
        return [_decode(row[0]) for row in connection.execute("SELECT payload FROM audit_events ORDER BY position")]
    if name == "support.ticket_messages":
        histories: dict[str, list[Any]] = {
            row[0]: [] for row in connection.execute("SELECT ticket_key FROM ticket_histories ORDER BY rowid")
        }
        for ticket_key, payload in connection.execute(
            "SELECT ticket_key, payload FROM ticket_messages ORDER BY ticket_key, position"
        ):
            histories[ticket_key].append(_decode(payload))
        return histories
    if name in DOCUMENT_TABLES:
        table = DOCUMENT_TABLES[name]
        return {
            key: _decode(payload)
            for key, payload in connection.execute(f"SELECT field_name, payload FROM {table}")  # nosec B608
        }
    table = MAPPING_TABLES[name]
    result = {
        key: _decode(payload)
        for key, payload in connection.execute(f"SELECT record_key, payload FROM {table} ORDER BY rowid")  # nosec B608
    }
    if name == "messaging.outbox":
        for event_key, recipient_key, payload in connection.execute(
            "SELECT event_key, recipient_key, payload FROM outbox_recipients ORDER BY rowid"
        ):
            result[event_key]["recipients"][recipient_key] = _decode(payload)
    return {"next_id": next_id, "items": result} if name in INDEXED_STORES else result


def write_store(connection: sqlite3.Connection, name: str, data: Any) -> None:
    if name == "audit.events":
        _sync_rows(connection, "audit_events", ("position",), ("payload",), enumerate(map(_encode, data)))
        return
    if name == "support.ticket_messages":
        _write_histories(connection, data)
        return
    if name in DOCUMENT_TABLES:
        table = DOCUMENT_TABLES[name]
        _sync_rows(
            connection, table, ("field_name",), ("payload",), ((key, _encode(value)) for key, value in data.items())
        )
        return
    table = MAPPING_TABLES[name]
    records = data["items"] if name in INDEXED_STORES else data
    fields = INDEX_FIELDS.get(table, ())
    rows = []
    recipients = []
    for key, value in records.items():
        payload = value
        if name == "messaging.outbox" and isinstance(value, dict) and "recipients" in value:
            payload = dict(value)
            raw_recipients = payload["recipients"]
            if not isinstance(raw_recipients, dict):
                raise SchemaError(f"outbox event {key} recipients must be an object")
            payload["recipients"] = {}
            for recipient_key, recipient in raw_recipients.items():
                if not isinstance(recipient, dict):
                    raise SchemaError(f"outbox event {key} recipient {recipient_key} must be an object")
                recipients.append(
                    (key, recipient_key, recipient.get("status"), recipient.get("next_attempt_at"), _encode(recipient))
                )
        indexed = tuple(
            str(value[field]) if isinstance(value, dict) and value.get(field) is not None else None for field in fields
        )
        rows.append((key, _encode(payload), *indexed))
    _sync_rows(connection, table, ("record_key",), ("payload", *fields), rows)
    if name == "messaging.outbox":
        _sync_rows(
            connection,
            "outbox_recipients",
            ("event_key", "recipient_key"),
            ("status", "next_attempt_at", "payload"),
            recipients,
        )


def _sync_rows(
    connection: sqlite3.Connection,
    table: str,
    key_fields: tuple[str, ...],
    fields: tuple[str, ...],
    rows: Iterable[tuple[Any, ...]],
) -> None:
    """Write only changed rows while preserving stable keys and insertion order."""

    key_count = len(key_fields)
    keys = ", ".join(key_fields)
    columns = ", ".join((*key_fields, *fields))
    # All identifiers originate in sqlite_schema; entity keys and values use bindings.
    existing = {
        row[:key_count]: row[key_count:]
        for row in connection.execute(f"SELECT {columns} FROM {table}")  # nosec B608
    }
    updates = ", ".join(f"{field}=excluded.{field}" for field in fields)
    placeholders = ", ".join("?" for _ in range(len(fields) + key_count))
    connection.executemany(
        f"INSERT INTO {table}({columns}) VALUES ({placeholders}) "  # nosec B608
        f"ON CONFLICT({keys}) DO UPDATE SET {updates}",
        (row for row in rows if existing.pop(row[:key_count], None) != row[key_count:]),
    )
    match_key = " AND ".join(f"{field}=?" for field in key_fields)
    connection.executemany(f"DELETE FROM {table} WHERE {match_key}", existing)  # nosec B608


def _write_histories(connection: sqlite3.Connection, histories: dict[str, Any]) -> None:
    for messages in histories.values():
        if not isinstance(messages, list):
            raise SchemaError("ticket history must be an array")
    existing = {row[0] for row in connection.execute("SELECT ticket_key FROM ticket_histories")}
    connection.executemany(
        "DELETE FROM ticket_histories WHERE ticket_key=?", [(key,) for key in existing - set(histories)]
    )
    connection.executemany(
        "INSERT INTO ticket_histories(ticket_key) VALUES (?)", [(key,) for key in histories if key not in existing]
    )
    _sync_rows(
        connection,
        "ticket_messages",
        ("ticket_key", "position"),
        ("payload",),
        (
            (key, index, _encode(message))
            for key, messages in histories.items()
            for index, message in enumerate(messages)
        ),
    )


def write_patch(db: sqlite3.Connection, name: str, patch: StorePatch | AuditAppend, previous: Any) -> None:
    if isinstance(patch, AuditAppend):
        last = db.execute("SELECT max(position) FROM audit_events").fetchone()[0]
        start = 0 if last is None else last + 1
        db.executemany(
            "INSERT INTO audit_events(position,payload) VALUES (?,?)", enumerate(map(_encode, patch.entries), start)
        )
        excess = len(previous) + len(patch.entries) - 2000
        if excess > 0:
            db.execute(
                "DELETE FROM audit_events WHERE position IN (SELECT position FROM audit_events ORDER BY position LIMIT ?)",
                (excess,),
            )
        return
    if name == "support.ticket_messages":
        db.executemany("DELETE FROM ticket_histories WHERE ticket_key=?", ((key,) for key in patch.removed))
        for key, history in patch.rows.items():
            prior = previous.get(key, [])
            if key not in previous:
                db.execute("INSERT INTO ticket_histories(ticket_key) VALUES (?)", (key,))
            # Legacy histories may have gaps. Use their actual keys instead
            # of assuming a new append belongs at position len(prior).
            positions = [
                pos
                for (pos,) in db.execute(
                    "SELECT position FROM ticket_messages WHERE ticket_key=? ORDER BY position", (key,)
                )
            ]
            if len(positions) != len(prior):
                raise SchemaError("ticket history changed without a revision")
            if len(history) < len(prior):
                db.execute(
                    "DELETE FROM ticket_messages WHERE ticket_key=? AND position>=?", (key, positions[len(history)])
                )
            start = positions[-1] + 1 if positions else 0
            db.executemany(
                "INSERT INTO ticket_messages(ticket_key,position,payload) VALUES (?,?,?) "
                "ON CONFLICT(ticket_key,position) DO UPDATE SET payload=excluded.payload",
                (
                    (key, positions[i] if i < len(prior) else start + i - len(prior), _encode(msg))
                    for i, msg in enumerate(history)
                    if i >= len(prior) or prior[i] != msg
                ),
            )
        return
    table = MAPPING_TABLES[name]
    fields = INDEX_FIELDS.get(table, ())
    columns = ", ".join(("record_key", "payload", *fields))
    updates = ", ".join(f"{field}=excluded.{field}" for field in ("payload", *fields))
    placeholders = ", ".join("?" for _ in range(2 + len(fields)))
    db.executemany(f"DELETE FROM {table} WHERE record_key=?", ((k,) for k in patch.removed))  # nosec B608
    for key, record in patch.rows.items():
        payload = record
        if name == "messaging.outbox":
            payload = {**record, "recipients": {}}
        values = tuple(str(record[k]) if record.get(k) is not None else None for k in fields)
        db.execute(
            f"INSERT INTO {table}({columns}) VALUES ({placeholders}) "  # nosec B608
            f"ON CONFLICT(record_key) DO UPDATE SET {updates}",
            (key, _encode(payload), *values),
        )
        if name == "messaging.outbox":
            prior_states = previous.get(key, {}).get("recipients", {})
            states = record["recipients"]
            db.executemany(
                "DELETE FROM outbox_recipients WHERE event_key=? AND recipient_key=?",
                ((key, uid) for uid in prior_states.keys() - states.keys()),
            )
            db.executemany(
                "INSERT INTO outbox_recipients(event_key,recipient_key,status,next_attempt_at,payload) VALUES (?,?,?,?,?) "
                "ON CONFLICT(event_key,recipient_key) DO UPDATE SET status=excluded.status,"
                "next_attempt_at=excluded.next_attempt_at,payload=excluded.payload",
                (
                    (key, uid, state.get("status"), state.get("next_attempt_at"), _encode(state))
                    for uid, state in states.items()
                    if prior_states.get(uid) != state
                ),
            )


__all__ = ["read_store", "read_zabbix_alerts", "write_store", "write_patch", "write_zabbix_alerts"]
