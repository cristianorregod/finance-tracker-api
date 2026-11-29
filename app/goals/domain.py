"""Goal domain: a savings target held in one asset account.

What is saved is the account balance; progress, the suggested monthly contribution and the
state are computed when read. See docs/design/phase-5-planning.md (sections 2 and 3, recipe
4.4).
"""

from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import Protocol

from app.core.dates import months_between
from app.core.numbers import ceil_div, round_up_to

MAX_NAME_LENGTH = 60


class GoalState(StrEnum):
    REACHED = "reached"
    # The target date passed before reaching the target.
    OVERDUE = "overdue"
    IN_PROGRESS = "in_progress"


@dataclass(frozen=True, slots=True)
class GoalValues:
    """Validated goal attributes, ready to persist."""

    name: str
    account_id: int
    # Minor units of the account currency; always positive.
    target_amount: int
    target_date: date | None


@dataclass(frozen=True, slots=True)
class Goal:
    id: int
    user_id: int
    name: str
    account_id: int
    target_amount: int
    target_date: date | None
    is_archived: bool
    created_at: datetime
    updated_at: datetime


def months_left(today: date, target_date: date) -> int:
    """Calendar months until the target month, at least 1."""
    return max(1, months_between(today, target_date))


def progress_percent(saved: int, target: int) -> int:
    """Saved over target as a whole percentage, between 0 and 100."""
    return max(0, min(100, saved * 100 // target))


def suggested_contribution(remaining: int, months: int, unit: int) -> int:
    """What is left divided by the months left, rounded up to a whole currency unit
    (``unit`` minor units)."""
    if remaining <= 0:
        return 0
    return round_up_to(ceil_div(remaining, months), unit)


def goal_state(saved: int, target: int, target_date: date | None, today: date) -> GoalState:
    if saved >= target:
        return GoalState.REACHED
    if target_date is not None and target_date < today:
        return GoalState.OVERDUE
    return GoalState.IN_PROGRESS


class GoalRepository(Protocol):
    def get(self, user_id: int, goal_id: int) -> Goal | None:
        """The goal if it exists and belongs to ``user_id``."""
        ...

    def list(self, user_id: int, *, include_archived: bool) -> list[Goal]: ...

    def active_for_account(self, account_id: int) -> Goal | None:
        """The account's goal that is not archived."""
        ...

    def add(self, user_id: int, values: GoalValues, *, now: datetime) -> Goal:
        """Persist a new goal. Raises ConflictError if the account already has one."""
        ...

    def update(self, goal_id: int, values: GoalValues, *, now: datetime) -> Goal: ...

    def archive(self, goal_id: int, *, now: datetime) -> Goal: ...

    def delete(self, goal_id: int) -> None: ...

    def account_in_use(self, account_id: int) -> bool: ...


class TransferReader(Protocol):
    def net_transfers(self, account_ids: list[int], start: date, end: date) -> dict[int, int]:
        """Transfers received minus transfers sent per account in ``start``..``end``, in each
        account's currency. Adjustments never count."""
        ...
