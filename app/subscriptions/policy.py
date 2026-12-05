"""Subscription plan constants and policy helpers."""

from calendar import monthrange
from collections.abc import Mapping
from datetime import datetime
from typing import Any

PLAN_MONTHS = 3
PLAN_MONTHLY_RUB = 100
PLAN_TOTAL_RUB = PLAN_MONTHS * PLAN_MONTHLY_RUB
MAX_PRICE_RUB = 1_000_000
DEFAULT_TRIAL_DURATION_HOURS = 24
MAX_CUSTOM_TRIAL_DURATION_HOURS = 24 * 365
MIN_CUSTOM_TRIAL_DURATION_HOURS = 1


def add_calendar_months(base: datetime, months: int) -> datetime:
    year, month = divmod(base.year * 12 + base.month - 1 + months, 12)
    month += 1
    return base.replace(year=year, month=month, day=min(base.day, monthrange(year, month)[1]))


def parse_price(value: object) -> int | None:
    """Accept a positive amount in whole rubles without rounding input."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    text = str(value).strip()
    if not text.isascii() or not text.isdigit() or len(text) > len(str(MAX_PRICE_RUB)):
        return None
    amount = int(text)
    return amount if 1 <= amount <= MAX_PRICE_RUB else None


def standard_price(settings: Mapping[str, Any]) -> int:
    """Use the deployed plan price until an owner configures a new amount."""
    return parse_price(settings.get("standard_price_rub")) or PLAN_TOTAL_RUB


def subscription_price(settings: Mapping[str, Any], user: Mapping[str, Any]) -> int:
    """Return this account's price for a standard subscription period."""
    return parse_price(user.get("personal_price_rub")) or standard_price(settings)


__all__ = [
    "DEFAULT_TRIAL_DURATION_HOURS",
    "MAX_CUSTOM_TRIAL_DURATION_HOURS",
    "MAX_PRICE_RUB",
    "MIN_CUSTOM_TRIAL_DURATION_HOURS",
    "PLAN_MONTHLY_RUB",
    "PLAN_MONTHS",
    "PLAN_TOTAL_RUB",
    "parse_price",
    "standard_price",
    "subscription_price",
]
