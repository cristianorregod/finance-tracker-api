"""Calendar arithmetic on local dates.

Month steps clamp to the end of the month: day 31 in a 30-day month is the 30th, and day 29
in a non-leap February is the 28th.
"""

from calendar import monthrange
from datetime import date


def days_in_month(year: int, month: int) -> int:
    return monthrange(year, month)[1]


def clamped_date(year: int, month: int, day: int) -> date:
    """``day`` of the month, or the month's last day when the month is shorter."""
    return date(year, month, min(day, days_in_month(year, month)))


def add_months(start: date, months: int, *, day: int | None = None) -> date:
    """The date ``months`` calendar months after ``start`` (before, if negative), on ``day``
    (default: the day of ``start``), clamped to the end of the month."""
    year, month_index = divmod(start.year * 12 + start.month - 1 + months, 12)
    return clamped_date(year, month_index + 1, day if day is not None else start.day)


def months_between(start: date, end: date) -> int:
    """Calendar months from the month of ``start`` to the month of ``end`` (days ignored)."""
    return (end.year - start.year) * 12 + end.month - start.month
