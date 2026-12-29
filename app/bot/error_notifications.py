"""Bounded in-process PTB error notifications, independent from the persistent outbox."""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any

from telegram.constants import ParseMode
from telegram.error import RetryAfter

from ..config import ERROR_NOTIFY_INTERVAL_SEC, logger
from ..messaging.audience import staff_for
from ..messaging.preferences import allowed
from ..messaging.telegram_network import PollingHealth, is_network_failure, log_request_failure, managed_delivery
from ..messaging.telegram_rate import extend_flood_gate, retry_after_seconds, wait_flood_gate
from ..runtime.diagnostics import safe_trace
from ..storage import get_user_meta_copy
from .error_reports import ErrorReport, describe_error
from .ui import clip_html_message, html_escape

_MAX_CARDS = 5
_WINDOW = 60.0
_MAX_GROUPS = 128
Delivery = tuple[int, bool, str]


@dataclass
class _Summary:
    count: int
    last: ErrorReport


@dataclass
class _Group:
    expires: float
    owner_only: bool
    first_code: str = ""
    # Count occurrences only for staff eligible at the time of each failure.
    pending: dict[int, _Summary] = field(default_factory=dict)

    def add(self, report: ErrorReport, recipients: list[int]) -> None:
        for uid in recipients:
            previous = self.pending.get(uid)
            self.pending[uid] = _Summary(previous.count + 1 if previous else 1, report)

    def lines(self, uid: int) -> str:
        summary = self.pending[uid]
        last = summary.last
        if self.first_code:
            title = f"{last.title} · {html_escape(last.error_type)} · <code>{self.first_code}</code>"
            count = f"Повторов · {summary.count}"
        else:
            title = "Достигнут лимит уведомлений"
            count = f"Дополнительных ошибок · {summary.count}"
        return f"{title}\n{count}\nПоследняя · {last.time:%d.%m.%Y %H:%M:%S %Z} · <code>{last.code}</code>"


class ErrorReporter:
    def __init__(self, polling: PollingHealth | None = None) -> None:
        self._polling = polling or PollingHealth()
        self._groups: dict[tuple[str, ...], _Group] = {}
        self._overflow: dict[bool, _Group] = {}
        self._cards: deque[float] = deque()
        self._slots = asyncio.Semaphore(4)

    def _due(self, now: float) -> list[Delivery]:
        summaries: dict[tuple[int, bool], list[str]] = defaultdict(list)
        for key, group in tuple(self._groups.items()):
            if group.expires <= now:
                del self._groups[key]
                for uid in group.pending:
                    summaries[uid, group.owner_only].append(group.lines(uid))
        for restricted, bucket in tuple(self._overflow.items()):
            if bucket.expires <= now:
                del self._overflow[restricted]
                for uid in bucket.pending:
                    summaries[uid, restricted].append(bucket.lines(uid))
        return [
            (uid, restricted, clip_html_message("📊 <b>Сводка ошибок бота</b>\n\n" + "\n\n".join(lines)))
            for (uid, restricted), lines in summaries.items()
        ]

    def _record(self, report: ErrorReport, recipients: list[int], now: float) -> list[Delivery]:
        # No await between checking a deadline and reserving the next delivery.
        deliveries = self._due(now)
        if not recipients:
            return deliveries
        if group := self._groups.get(report.key):
            group.add(report, recipients)
            return deliveries
        while self._cards and self._cards[0] <= now - _WINDOW:
            self._cards.popleft()
        if len(self._cards) >= _MAX_CARDS or len(self._groups) >= _MAX_GROUPS:
            bucket = self._overflow.setdefault(report.owner_only, _Group(now + _WINDOW, report.owner_only))
            bucket.add(report, recipients)
            return deliveries

        self._cards.append(now)
        self._groups[report.key] = _Group(now + ERROR_NOTIFY_INTERVAL_SEC, report.owner_only, report.code)
        card = report.card()
        deliveries.extend((uid, report.owner_only, card) for uid in recipients)
        return deliveries

    async def on_error(self, update: object, context: Any) -> None:
        try:
            error = context.error
            network = is_network_failure(error)
            if network and update is None and getattr(context, "job", None) is None:
                self._polling.failed(error)
                return
            report = describe_error(update, context)
            details = {
                "error_id": report.code,
                "section": report.section,
                "error_type": report.error_type,
                "user_id": report.user_id,
                "action": report.action,
                "job": report.job,
                "location": report.location or None,
                "function": report.function or None,
            }
            if network:
                log_request_failure(error, **details)
                return
            logger.error(
                "Unhandled exception",
                extra={
                    **details,
                    "trace": safe_trace(error, error.__traceback__) if isinstance(error, BaseException) else None,
                },
            )
            recipients = staff_for("bot_error", {"owner_only": report.owner_only})
            deliveries = self._record(report, recipients, time.monotonic())
            await self._send(context.bot, deliveries)
        except Exception:
            logger.exception("Could not process error notification", extra={"action": "error_notification_failed"})

    async def flush(self, context: Any) -> None:
        try:
            await self._send(context.bot, self._due(time.monotonic()))
        except Exception:
            logger.exception("Could not deliver error summaries", extra={"action": "error_summary_failed"})

    async def _send(self, bot: Any, deliveries: list[Delivery]) -> None:
        async def send(uid: int, owner_only: bool, text: str) -> None:
            async with self._slots:
                await wait_flood_gate()
                if allowed(get_user_meta_copy(uid), "bot_error", {"owner_only": owner_only}):
                    with managed_delivery():
                        await bot.send_message(chat_id=uid, text=text, parse_mode=ParseMode.HTML)

        async def notify(uid: int, owner_only: bool, text: str) -> None:
            try:
                await asyncio.wait_for(send(uid, owner_only, text), timeout=10)
            except RetryAfter as exc:
                delay = retry_after_seconds(exc, minimum=1.0) + 0.5
                await extend_flood_gate(delay)
                logger.warning("Error notification rate limited", extra={"user_id": uid, "retry_sec": delay})
            except Exception as exc:
                logger.warning("Error notification failed", extra={"user_id": uid, "error_type": type(exc).__name__})

        if deliveries:
            await asyncio.gather(*(notify(*item) for item in deliveries))
