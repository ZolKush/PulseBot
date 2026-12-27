"""Typed active and scheduled maintenance records."""

from __future__ import annotations

from typing import Literal, TypedDict

MaintUrgency = Literal["urgent", "planned"]


class Maintenance(TypedDict, total=False):
    id: str
    active: bool
    indefinite: bool
    scope: str
    scope_label: str
    scope_fingerprint: str
    urgency: MaintUrgency
    duration_min: int
    started_at: str
    expected_end: str
    overdue_reminded_for: str
    author_id: int | None
    author_name: str
    author_signature_version: int
    updated_at: str


class ScheduledMaintenance(TypedDict, total=False):
    id: str
    scope: str
    scope_label: str
    scope_fingerprint: str
    urgency: MaintUrgency
    duration_min: int
    scheduled_start: str
    scheduled_end: str
    author_id: int | None
    author_name: str
    author_signature_version: int
    created_at: str
    updated_at: str
    notified_thresholds: list[int]
    announced_thresholds: list[int]
    notified_start: bool
