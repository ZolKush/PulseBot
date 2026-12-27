"""Indexed selection and atomic receipt updates for the shared SQLite outbox."""

from __future__ import annotations

import uuid
from contextlib import closing
from datetime import datetime, timezone
from typing import Any

from ..messaging.outbox_state import parse_time
from .errors import StorageConflictError
from .sqlite_backend import SQLiteBackend
from .sqlite_records import _encode


def due(backend: SQLiteBackend, limit: int) -> list[tuple[str, str, int]]:
    # SQLite rounds to milliseconds and cannot parse some legacy ISO offsets.
    # Resolve ties and unknown formats before LIMIT so future rows cannot starve the queue.
    now = datetime.now(timezone.utc)
    with closing(backend.connect(read_only=True)) as db:
        db.create_function("legacy_due", 1, lambda value: parse_time(value) <= now)
        rows = db.execute(
            "SELECT e.origin, r.event_key, r.recipient_key FROM outbox_recipients r "
            "JOIN outbox_events e ON e.record_key=r.event_key "
            "WHERE (r.status IS NULL OR r.status IN ('','pending','delivered_pending_registration')) "
            "AND CAST(r.recipient_key AS INTEGER)>0 AND CAST(CAST(r.recipient_key AS INTEGER) AS TEXT)=r.recipient_key "
            "AND CASE WHEN julianday(r.next_attempt_at)>julianday(:now) THEN 0 "
            "WHEN julianday(r.next_attempt_at)<julianday(:now) THEN 1 ELSE legacy_due(r.next_attempt_at) END "
            "ORDER BY e.created_at,e.rowid,r.rowid LIMIT :limit",
            {"now": now.isoformat(), "limit": limit},
        )
        return [(source, key, int(uid)) for source, key, uid in rows]


def save(
    backend: SQLiteBackend,
    revision: int,
    source: str,
    key: str,
    uid: int,
    state: dict[str, Any],
    *,
    retain: bool = False,
) -> tuple[bool, str]:
    """Commit a single receipt and retire the last completed event atomically."""
    with closing(backend.connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        tx_id = uuid.uuid4().hex
        changed = db.execute(
            "UPDATE storage_metadata SET revision=revision+1,transaction_id=? WHERE singleton=1 AND revision=?",
            (tx_id, revision),
        )
        if changed.rowcount != 1:
            raise StorageConflictError("stale outbox revision")
        changed = db.execute(
            "UPDATE outbox_recipients SET status=?,next_attempt_at=?,payload=? "
            "WHERE event_key=? AND recipient_key=? AND (status IS NULL OR status IN ('','pending','delivered_pending_registration')) "
            "AND EXISTS (SELECT 1 FROM outbox_events WHERE record_key=? AND origin=?)",
            (state["status"], state["next_attempt_at"], _encode(state), key, str(uid), key, source),
        )
        if changed.rowcount != 1:
            raise StorageConflictError("outbox recipient no longer active")
        removed = False
        if not retain and state["status"] in {"terminal", "delivered"}:
            removed = (
                db.execute(
                    "DELETE FROM outbox_events WHERE record_key=? AND NOT EXISTS ("
                    "SELECT 1 FROM outbox_recipients WHERE event_key=? AND "
                    "(status IS NULL OR status NOT IN ('terminal','delivered')))",
                    (key, key),
                ).rowcount
                == 1
            )
        if (
            db.execute("UPDATE store_revisions SET revision=revision+1 WHERE store_name='messaging.outbox'").rowcount
            != 1
        ):
            raise StorageConflictError("missing outbox revision")
        return removed, tx_id
