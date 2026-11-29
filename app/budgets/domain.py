"""Budget domain: settings, periods and lines, plus the pure calculations behind the budget
status (pace, halves, rollover).

Planning never touches the ledger: spending is always computed from the movements. See
docs/design/phase-5-planning.md (sections 2 and 3).
"""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Protocol

from app.core.dates import add_months

DEFAULT_START_DAY = 1
# Day 28 exists in every month, so every period starts on its configured day.
MAX_START_DAY = 28
DEFAULT_FIXED_RAMP_DAYS = 10
MAX_FIXED_RAMP_DAYS = 15
# Halves of a period: days 1-15 and 16-D.
FIRST_HALF_DAYS = 15


class LineBehavior(StrEnum):
    # Expected in full early in the period: rent, installments.
    FIXED = "fixed"
    # Spent evenly across the period: groceries.
    VARIABLE = "variable"


@dataclass(frozen=True, slots=True)
class BudgetSettings:
    start_day: int = DEFAULT_START_DAY
    # Days over which the pace counts fixed expenses in full.
    fixed_ramp_days: int = DEFAULT_FIXED_RAMP_DAYS


@dataclass(frozen=True, slots=True)
class Period:
    """A budget period; both dates are inclusive. ``id`` is None while it is not saved."""

    starts_on: date
    ends_on: date
    id: int | None = None

    @property
    def is_saved(self) -> bool:
        return self.id is not None

    @property
    def days(self) -> int:
        return (self.ends_on - self.starts_on).days + 1

    def day_of(self, on: date) -> int:
        """1 for ``starts_on``, ``days`` for ``ends_on``."""
        return (on - self.starts_on).days + 1

    def contains(self, on: date) -> bool:
        return self.starts_on <= on <= self.ends_on


@dataclass(frozen=True, slots=True)
class BudgetLine:
    # A category or a group (a group line covers the group and its categories).
    category_id: int
    # Planned amount in minor units of the base currency; always positive.
    amount: int
    behavior: LineBehavior
    # Whether what is left (or overspent) carries into the next period.
    rollover: bool


@dataclass(frozen=True, slots=True)
class PeriodBudget:
    """The lines that apply to a period: its own when it is saved, otherwise the ones of the
    last saved period before it (``inherited_from``)."""

    period: Period
    lines: tuple[BudgetLine, ...]
    inherited_from: Period | None


def natural_period(on: date, start_day: int) -> tuple[date, date]:
    """The period containing ``on`` for a start day, ignoring saved periods: from ``start_day``
    to the day before ``start_day`` of the next month (day 1: the calendar month)."""
    start = date(on.year, on.month, start_day)
    if on.day < start_day:
        start = add_months(start, -1)
    return start, add_months(start, 1) - timedelta(days=1)


def planned_through(day: int, *, fixed: int, variable: int, days: int, ramp_days: int) -> int:
    """Planned spending from day 1 through ``day`` (0 before the period starts):

    ``fixed × min(d, R) ÷ R + variable × d ÷ D``, with R = min(ramp days, D) and integer
    division, so planned(D) is exactly fixed + variable.
    """
    if day <= 0:
        return 0
    day = min(day, days)
    ramp = min(ramp_days, days)
    return fixed * min(day, ramp) // ramp + variable * day // days


def half_ranges(days: int) -> list[tuple[int, int]]:
    """First and last day of each half of a period: 1-15 and 16-D (a single half when the
    period is 15 days or shorter)."""
    if days <= FIRST_HALF_DAYS:
        return [(1, days)]
    return [(1, FIRST_HALF_DAYS), (FIRST_HALF_DAYS + 1, days)]


def coverage(line_category_ids: Sequence[int], parent_of: dict[int, int | None]) -> dict[int, int]:
    """Which line covers each category: its own line or, failing that, the line of its group.

    Categories missing from the result are unbudgeted. A category with its own line is never
    counted again in its group's line, so the lines and the unbudgeted spending always add up
    to the total.
    """
    lined = set(line_category_ids)
    covered: dict[int, int] = {}
    for category_id, parent_id in parent_of.items():
        if category_id in lined:
            covered[category_id] = category_id
        elif parent_id is not None and parent_id in lined:
            covered[category_id] = parent_id
    return covered


def merge_lines(
    lines: Sequence[BudgetLine], source_id: int, target_id: int, parent_of: dict[int, int | None]
) -> list[BudgetLine]:
    """A period's lines after merging category ``source_id`` into ``target_id``.

    The source line moves to the target, adding up when the target already has one. Then a
    group left with both a group line and category lines folds the category lines into the
    group line, so the group keeps one kind of line and the planned total does not change.
    """
    by_category = {line.category_id: line for line in lines}
    moved = by_category.pop(source_id, None)
    if moved is not None:
        existing = by_category.get(target_id)
        by_category[target_id] = (
            replace(existing, amount=existing.amount + moved.amount)
            if existing is not None
            else replace(moved, category_id=target_id)
        )
    for category_id in list(by_category):
        parent_id = parent_of.get(category_id)
        if parent_id is not None and parent_id in by_category:
            group_line = by_category[parent_id]
            folded = by_category.pop(category_id)
            by_category[parent_id] = replace(group_line, amount=group_line.amount + folded.amount)
    return list(by_category.values())


@dataclass(frozen=True, slots=True)
class RolloverStep:
    """One earlier period of a rollover chain: its lines and its spending per line."""

    lines: dict[int, BudgetLine]
    spent: dict[int, int]


def rollover_carry(steps_oldest_first: Sequence[RolloverStep]) -> dict[int, int]:
    """Carry into the period after the last step, per category.

    A category carries ``limit − spent`` of the previous period when its line there had
    ``rollover``; the previous limit already includes its own carry, so the carry accumulates
    while the chain lasts and can be negative.
    """
    carry: dict[int, int] = {}
    for step in steps_oldest_first:
        carry = {
            category_id: line.amount + carry.get(category_id, 0) - step.spent.get(category_id, 0)
            for category_id, line in step.lines.items()
            if line.rollover
        }
    return carry


class BudgetSettingsRepository(Protocol):
    def get(self, user_id: int) -> BudgetSettings | None:
        """The user's settings; None means the defaults apply."""
        ...

    def save(self, user_id: int, settings: BudgetSettings, *, now: datetime) -> None: ...


class BudgetPeriodRepository(Protocol):
    def containing(self, user_id: int, on: date) -> Period | None:
        """The saved period that contains ``on``."""
        ...

    def last_ending_before(self, user_id: int, on: date) -> Period | None:
        """The latest saved period that ends before ``on``."""
        ...

    def first_starting_after(self, user_id: int, on: date) -> Period | None:
        """The earliest saved period that starts after ``on``."""
        ...

    def add(self, user_id: int, *, starts_on: date, ends_on: date, now: datetime) -> Period: ...

    def lines(self, period_id: int) -> list[BudgetLine]: ...

    def save_lines(
        self, user_id: int, period_id: int, lines: Sequence[BudgetLine], *, now: datetime
    ) -> None:
        """Make ``lines`` the period's lines (keyed by category)."""
        ...

    def saved_period_ids(self, user_id: int) -> list[int]: ...

    def category_in_use(self, category_id: int) -> bool:
        """Whether any line points at the category."""
        ...
