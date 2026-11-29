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

from app.categories.domain import Category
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


@dataclass(frozen=True, slots=True)
class LineFund:
    """The fund covering a line's category: the line keeps its planned amount (the plan) and
    shows the fund's available money (the money)."""

    account_id: int
    name: str
    available: int


@dataclass(frozen=True, slots=True)
class LineStatus:
    line: BudgetLine
    category: Category
    # Carried from the previous period (rollover); can be negative.
    carry: int
    spent: int
    # Variable lines only: where spending should be today (limit × d ÷ D).
    pace_today: int | None
    fund: LineFund | None = None

    @property
    def limit(self) -> int:
        return self.line.amount + self.carry

    @property
    def remaining(self) -> int:
        return self.limit - self.spent

    @property
    def over_by(self) -> int | None:
        return self.spent - self.limit if self.spent > self.limit else None

    @property
    def over_percent(self) -> int | None:
        """How much the line is over, as a rounded percentage of its limit."""
        over_by = self.over_by
        if over_by is None or self.limit <= 0:
            return None
        return (over_by * 200 + self.limit) // (2 * self.limit)


@dataclass(frozen=True, slots=True)
class UnbudgetedSpending:
    category: Category
    spent: int
    # The spending rounded up to the next multiple of 50,000 (base currency units).
    suggested_amount: int


@dataclass(frozen=True, slots=True)
class HalfStatus:
    starts_on: date
    ends_on: date
    planned: int
    spent: int


class PaceStatus(StrEnum):
    OVER = "over"
    UNDER = "under"
    # Within the tolerance of the planned spending.
    ON_PACE = "on_pace"


@dataclass(frozen=True, slots=True)
class BudgetStatus:
    on: date
    budget: PeriodBudget
    # Day of the period (1 = starts_on) and totals of the line limits by behavior.
    day: int
    fixed: int
    variable: int
    # Everything spent in the period, budgeted or not.
    spent: int
    unbudgeted_spent: int
    planned_today: int
    pace_status: PaceStatus
    lines: tuple[LineStatus, ...]
    # Categories without a line (nor a group line) that have positive spending.
    unbudgeted: tuple[UnbudgetedSpending, ...]
    halves: tuple[HalfStatus, ...]
    # Planned spending through each day of the period (index 0 = day 1).
    planned_by_day: tuple[int, ...]

    @property
    def total(self) -> int:
        return self.fixed + self.variable

    @property
    def pace_diff(self) -> int:
        """Spent minus planned through today: positive means over the pace."""
        return self.spent - self.planned_today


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
