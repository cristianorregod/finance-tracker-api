"""Loan domain: a card per credit (vehicle, mortgage, ...) that tracks its installments.

A loan is not an account and creates no movements: each installment is still an expense in
the loan's category. Installments are counted by calendar (installment k is due k − 1 months
after the first one, on the same day or the last day of a shorter month). See
docs/design/phase-5-planning.md (sections 2 and 3, recipe 4.5).
"""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol

from app.core.dates import add_months, months_between

MAX_NAME_LENGTH = 60
MAX_INSTALLMENTS = 600


@dataclass(frozen=True, slots=True)
class LoanValues:
    """Validated loan attributes, ready to persist."""

    name: str
    # Total debited per installment, in minor units of the base currency.
    installment_amount: int
    installments_total: int
    # Its day of the month is the payment day of every installment.
    first_due_on: date
    # The expense category of the installments (e.g. Créditos > Vehículo).
    category_id: int
    # The account that pays, for upcoming payments.
    account_id: int | None


@dataclass(frozen=True, slots=True)
class Loan:
    id: int
    user_id: int
    name: str
    installment_amount: int
    installments_total: int
    first_due_on: date
    category_id: int
    account_id: int | None
    is_archived: bool
    created_at: datetime
    updated_at: datetime

    def due_on(self, number: int) -> date:
        return installment_due_on(self.first_due_on, number)

    @property
    def last_due_on(self) -> date:
        return self.due_on(self.installments_total)


def installment_due_on(first_due_on: date, number: int) -> date:
    """Due date of installment ``number`` (1 = the first)."""
    return add_months(first_due_on, number - 1, day=first_due_on.day)


def installments_due(first_due_on: date, total: int, today: date) -> int:
    """How many installments are due on or before ``today``, capped at ``total``."""
    months = months_between(first_due_on, today)
    if months < 0:
        return 0
    due = months + 1 if installment_due_on(first_due_on, months + 1) <= today else months
    return min(due, total)


def installment_number(first_due_on: date, due_on: date) -> int:
    """The number of the installment due in the month of ``due_on``."""
    return months_between(first_due_on, due_on) + 1


class LoanRepository(Protocol):
    def get(self, user_id: int, loan_id: int) -> Loan | None:
        """The loan if it exists and belongs to ``user_id``."""
        ...

    def list(self, user_id: int, *, include_archived: bool) -> list[Loan]: ...

    def active_for_category(self, category_id: int) -> Loan | None: ...

    def add(self, user_id: int, values: LoanValues, *, now: datetime) -> Loan:
        """Persist a new loan. Raises ConflictError if an active loan uses the category."""
        ...

    def update(self, loan_id: int, values: LoanValues, *, now: datetime) -> Loan: ...

    def archive(self, loan_id: int, *, now: datetime) -> Loan: ...

    def delete(self, loan_id: int) -> None: ...

    def move_category(self, source_id: int, target_id: int, *, now: datetime) -> None: ...

    def category_in_use(self, category_id: int) -> bool: ...

    def account_in_use(self, account_id: int) -> bool: ...


class LoanLedger(Protocol):
    def has_expense(self, category_id: int, start: date, end: date) -> bool:
        """Whether an expense in the category is dated in ``start``..``end``."""
        ...

    def income_between(self, user_id: int, start: date, end: date) -> int:
        """Income in base minor units dated in ``start``..``end``."""
        ...
