"""Recurrence domain: templates of repeating movements (salary, rent, subscriptions).

Occurrences are computed from the template; only resolved ones are stored (confirmed with a
real transaction, or skipped). Nothing pending ever enters the ledger. See
docs/design/phase-5-planning.md (sections 2 and 3, recipes 4.5 and 4.6).
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Protocol

from app.core.dates import clamped_date
from app.core.numbers import ceil_div

MAX_NAME_LENGTH = 60


class RecurrenceKind(StrEnum):
    INCOME = "income"
    EXPENSE = "expense"
    # Contributions to funds or savings.
    TRANSFER = "transfer"


class Frequency(StrEnum):
    WEEKLY = "weekly"
    BIWEEKLY = "biweekly"
    MONTHLY = "monthly"
    # Twice a month, e.g. the 15th and the last day.
    SEMIMONTHLY = "semimonthly"
    YEARLY = "yearly"


# How many days of the month each frequency takes (the others use the anchor date).
DAYS_OF_MONTH_COUNT = {Frequency.MONTHLY: 1, Frequency.SEMIMONTHLY: 2}


class OccurrenceStatus(StrEnum):
    CONFIRMED = "confirmed"
    SKIPPED = "skipped"


@dataclass(frozen=True, slots=True)
class Schedule:
    frequency: Frequency
    # The first occurrence; it sets the weekday (weekly) or the day of the year (yearly).
    anchor_on: date
    ends_on: date | None
    # monthly: one day, semimonthly: two (31 = the last day of the month).
    days_of_month: tuple[int, ...] = ()

    def dates_between(self, start: date, end: date) -> list[date]:
        """Occurrence dates in ``start``..``end`` (both inclusive), in order."""
        start = max(start, self.anchor_on)
        if self.ends_on is not None:
            end = min(end, self.ends_on)
        if start > end:
            return []
        if self.frequency in (Frequency.WEEKLY, Frequency.BIWEEKLY):
            step = 7 if self.frequency is Frequency.WEEKLY else 14
            day = self.anchor_on + timedelta(
                days=ceil_div((start - self.anchor_on).days, step) * step
            )
            dates = []
            while day <= end:
                dates.append(day)
                day += timedelta(days=step)
            return dates
        if self.frequency is Frequency.YEARLY:
            candidates = {
                clamped_date(year, self.anchor_on.month, self.anchor_on.day)
                for year in range(start.year, end.year + 1)
            }
        else:
            candidates = set()
            year, month = start.year, start.month
            while (year, month) <= (end.year, end.month):
                candidates.update(clamped_date(year, month, day) for day in self.days_of_month)
                year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        return sorted(day for day in candidates if start <= day <= end)

    def occurs_on(self, day: date) -> bool:
        return self.dates_between(day, day) == [day]


@dataclass(frozen=True, slots=True)
class RecurrenceValues:
    """Validated template attributes, ready to persist."""

    name: str
    kind: RecurrenceKind
    # Positive, in minor units of the account currency.
    amount: int
    # Shown with "≈" (utilities and other bills that vary).
    is_estimate: bool
    account_id: int
    # Transfers only.
    to_account_id: int | None
    # Income and expenses only.
    category_id: int | None
    description: str | None
    payee: str | None
    schedule: Schedule
    # The installment of a loan.
    loan_id: int | None
    is_active: bool


@dataclass(frozen=True, slots=True)
class Recurrence:
    id: int
    user_id: int
    values: RecurrenceValues
    created_at: datetime
    updated_at: datetime

    @property
    def schedule(self) -> Schedule:
        return self.values.schedule


@dataclass(frozen=True, slots=True)
class Occurrence:
    recurrence_id: int
    due_on: date
    status: OccurrenceStatus
    # The movement of a confirmed occurrence. Deleting it deletes the occurrence, which is
    # pending again.
    transaction_id: int | None


class RecurrenceRepository(Protocol):
    def get(self, user_id: int, recurrence_id: int) -> Recurrence | None:
        """The template if it exists and belongs to ``user_id``."""
        ...

    def list(self, user_id: int, *, active_only: bool) -> list[Recurrence]: ...

    def for_loan(self, loan_id: int) -> Recurrence | None: ...

    def add(self, user_id: int, values: RecurrenceValues, *, now: datetime) -> Recurrence:
        """Persist a new template. Raises ConflictError if the loan already has one."""
        ...

    def update(
        self, recurrence_id: int, values: RecurrenceValues, *, now: datetime
    ) -> Recurrence: ...

    def delete(self, recurrence_id: int) -> None:
        """Delete the template and its occurrences; their transactions stay."""
        ...

    def move_category(self, source_id: int, target_id: int, *, now: datetime) -> None: ...

    def category_in_use(self, category_id: int) -> bool: ...

    def account_in_use(self, account_id: int) -> bool: ...


class OccurrenceRepository(Protocol):
    def get(self, recurrence_id: int, due_on: date) -> Occurrence | None: ...

    def between(self, recurrence_ids: Sequence[int], start: date, end: date) -> list[Occurrence]:
        """Resolved occurrences of the templates due in ``start``..``end``."""
        ...

    def add(self, user_id: int, occurrence: Occurrence, *, now: datetime) -> Occurrence:
        """Persist a resolved occurrence. Raises ConflictError when it is already resolved or
        the transaction already belongs to another occurrence."""
        ...

    def delete(self, recurrence_id: int, due_on: date) -> None: ...

    def is_linked(self, transaction_id: int) -> bool: ...
