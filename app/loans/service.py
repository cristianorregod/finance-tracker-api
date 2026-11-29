"""Loan use cases. Every operation is scoped to the calling user; loans never touch the ledger."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import Any, Protocol

from app.accounts.domain import Account
from app.categories.domain import Category, CategoryKind
from app.core.clock import Clock, local_today
from app.core.dates import add_months
from app.core.errors import ConflictError, DomainValidationError, NotFoundError
from app.currencies.domain import Currency, Money, get_currency
from app.identity.domain import User
from app.loans.domain import (
    MAX_INSTALLMENTS,
    MAX_NAME_LENGTH,
    Loan,
    LoanLedger,
    LoanRepository,
    LoanValues,
    installments_due,
)

LOAN_NOT_FOUND_MESSAGE = "Loan not found"
CATEGORY_TAKEN_MESSAGE = "Another active loan already uses this category"
# The income average covers this many complete calendar months before the current one.
INCOME_MONTHS = 3


class AccountReader(Protocol):
    def get(self, user_id: int, account_id: int) -> Account | None: ...


class CategoryReader(Protocol):
    def get(self, user_id: int, category_id: int) -> Category | None: ...

    def list_for_user(self, user_id: int) -> list[Category]: ...


class UserReader(Protocol):
    def get_by_id(self, user_id: int) -> User | None: ...


class LoanRecurrences(Protocol):
    def ids_by_loan(self, user_id: int) -> dict[int, int]:
        """The recurrence of each loan that has one ("Agregar a próximos pagos")."""
        ...


@dataclass(frozen=True, slots=True)
class LoanInput:
    """Loan attributes as clients send them (the installment as a decimal string in the base
    currency)."""

    name: str
    installment_amount: str
    installments_total: int
    first_due_on: date
    category_id: int
    account_id: int | None = None


@dataclass(frozen=True, slots=True)
class Installment:
    number: int
    due_on: date


@dataclass(frozen=True, slots=True)
class LoanStatus:
    loan: Loan
    category: Category
    # Installments due by today ("pagadas", by calendar) and the ones left.
    paid: int
    remaining: int
    # Remaining × installment: an approximation, not the bank's balance.
    pending_amount: int
    next_installment: Installment | None
    # The last installment due by today, and whether an expense in the loan's category was
    # recorded in its month.
    last_due: Installment | None
    last_due_registered: bool | None
    # The recurrence that lists its installments in upcoming payments.
    recurrence_id: int | None = None


@dataclass(frozen=True, slots=True)
class LoanSummary:
    currency: Currency
    # Installments per month of the active loans that are not finished.
    monthly_total: int
    # Average monthly income of the last three complete months; None without income.
    average_income: int | None
    income_percent: int | None
    loans: tuple[LoanStatus, ...]


def _month_bounds(day: date) -> tuple[date, date]:
    start = day.replace(day=1)
    return start, add_months(start, 1) - timedelta(days=1)


class LoanService:
    def __init__(
        self,
        *,
        loans: LoanRepository,
        accounts: AccountReader,
        categories: CategoryReader,
        users: UserReader,
        ledger: LoanLedger,
        clock: Clock,
        recurrences: LoanRecurrences | None = None,
    ) -> None:
        self._loans = loans
        self._accounts = accounts
        self._categories = categories
        self._users = users
        self._ledger = ledger
        self._clock = clock
        self._recurrences = recurrences

    def base_currency(self, user_id: int) -> Currency:
        return get_currency(self._user(user_id).base_currency)

    def summary(self, user_id: int, *, include_archived: bool = False) -> LoanSummary:
        today = self._today(user_id)
        loans = self._loans.list(user_id, include_archived=include_archived)
        statuses = self._statuses(user_id, loans, today)
        monthly_total = sum(
            item.loan.installment_amount
            for item in statuses
            if not item.loan.is_archived and item.remaining > 0
        )
        this_month = today.replace(day=1)
        income = self._ledger.income_between(
            user_id, add_months(this_month, -INCOME_MONTHS), this_month - timedelta(days=1)
        )
        average = income // INCOME_MONTHS if income > 0 else None
        return LoanSummary(
            currency=self.base_currency(user_id),
            monthly_total=monthly_total,
            average_income=average,
            income_percent=(
                (monthly_total * 200 + average) // (2 * average) if average is not None else None
            ),
            loans=tuple(statuses),
        )

    def get_status(self, user_id: int, loan_id: int) -> LoanStatus:
        loan = self._loan(user_id, loan_id)
        return self._statuses(user_id, [loan], self._today(user_id))[0]

    def get_loan(self, user_id: int, loan_id: int) -> Loan:
        return self._loan(user_id, loan_id)

    def create_loan(self, user_id: int, data: LoanInput) -> Loan:
        values = self._validate(user_id, data, current=None)
        return self._loans.add(user_id, values, now=self._clock.now())

    def update_loan(self, user_id: int, loan_id: int, changes: Mapping[str, Any]) -> Loan:
        loan = self._loan(user_id, loan_id)
        current = LoanInput(
            name=loan.name,
            installment_amount=Money(
                loan.installment_amount, self.base_currency(user_id)
            ).to_decimal_string(),
            installments_total=loan.installments_total,
            first_due_on=loan.first_due_on,
            category_id=loan.category_id,
            account_id=loan.account_id,
        )
        values = self._validate(user_id, replace(current, **changes), current=loan)
        return self._loans.update(loan.id, values, now=self._clock.now())

    def archive_loan(self, user_id: int, loan_id: int) -> Loan:
        loan = self._loan(user_id, loan_id)
        if loan.is_archived:
            return loan
        return self._loans.archive(loan.id, now=self._clock.now())

    def delete_loan(self, user_id: int, loan_id: int) -> None:
        self._loans.delete(self._loan(user_id, loan_id).id)

    # --- Helpers ---------------------------------------------------------------------------

    def _statuses(self, user_id: int, loans: Sequence[Loan], today: date) -> list[LoanStatus]:
        categories = {c.id: c for c in self._categories.list_for_user(user_id)}
        recurrences = self._recurrences.ids_by_loan(user_id) if self._recurrences else {}
        statuses = []
        for loan in loans:
            paid = installments_due(loan.first_due_on, loan.installments_total, today)
            remaining = loan.installments_total - paid
            last_due = Installment(paid, loan.due_on(paid)) if paid > 0 else None
            registered = None
            if last_due is not None:
                registered = self._ledger.has_expense(
                    loan.category_id, *_month_bounds(last_due.due_on)
                )
            statuses.append(
                LoanStatus(
                    loan=loan,
                    category=categories[loan.category_id],
                    paid=paid,
                    remaining=remaining,
                    pending_amount=remaining * loan.installment_amount,
                    next_installment=(
                        Installment(paid + 1, loan.due_on(paid + 1)) if remaining > 0 else None
                    ),
                    last_due=last_due,
                    last_due_registered=registered,
                    recurrence_id=recurrences.get(loan.id),
                )
            )
        return statuses

    def _validate(self, user_id: int, data: LoanInput, *, current: Loan | None) -> LoanValues:
        name = data.name.strip()
        if not name or len(name) > MAX_NAME_LENGTH:
            raise DomainValidationError(f"Name must be between 1 and {MAX_NAME_LENGTH} characters")
        installment = Money.parse(data.installment_amount, self.base_currency(user_id))
        if installment.amount <= 0:
            raise DomainValidationError("installment_amount must be greater than zero")
        if not 1 <= data.installments_total <= MAX_INSTALLMENTS:
            raise DomainValidationError(
                f"installments_total must be between 1 and {MAX_INSTALLMENTS}"
            )
        category = self._categories.get(user_id, data.category_id)
        if category is None:
            raise NotFoundError("Category not found")
        if category.kind is not CategoryKind.EXPENSE or category.is_group:
            raise DomainValidationError(
                "A loan needs an expense category inside a group (e.g. Créditos > Vehículo)"
            )
        changed_category = current is None or current.category_id != category.id
        if changed_category and category.is_archived:
            raise DomainValidationError(f"Category {category.name!r} is archived")
        if current is None or not current.is_archived:
            other = self._loans.active_for_category(category.id)
            if other is not None and (current is None or other.id != current.id):
                raise ConflictError(CATEGORY_TAKEN_MESSAGE)
        if data.account_id is not None:
            account = self._accounts.get(user_id, data.account_id)
            if account is None:
                raise NotFoundError("Account not found")
            changed_account = current is None or current.account_id != account.id
            if changed_account and account.is_archived:
                raise DomainValidationError(f"Account {account.name!r} is archived")
        return LoanValues(
            name=name,
            installment_amount=installment.amount,
            installments_total=data.installments_total,
            first_due_on=data.first_due_on,
            category_id=category.id,
            account_id=data.account_id,
        )

    def _loan(self, user_id: int, loan_id: int) -> Loan:
        loan = self._loans.get(user_id, loan_id)
        if loan is None:
            raise NotFoundError(LOAN_NOT_FOUND_MESSAGE)
        return loan

    def _today(self, user_id: int) -> date:
        return local_today(self._clock, self._user(user_id).timezone)

    def _user(self, user_id: int) -> User:
        user = self._users.get_by_id(user_id)
        if user is None:
            raise NotFoundError("User not found")
        return user


class LoanCategoryReferences:
    """Categories' ``CategoryReferences`` port: loans point at categories."""

    def __init__(self, *, loans: LoanRepository, clock: Clock) -> None:
        self._loans = loans
        self._clock = clock

    def describe_use(self, category_id: int) -> str | None:
        return "a loan" if self._loans.category_in_use(category_id) else None

    def reassign(self, user_id: int, source_id: int, target_id: int) -> None:
        if not self._loans.category_in_use(source_id):
            return
        source = self._loans.active_for_category(source_id)
        target = self._loans.active_for_category(target_id)
        if source is not None and target is not None:
            raise ConflictError(
                "Both categories have an active loan; archive one of them before merging"
            )
        self._loans.move_category(source_id, target_id, now=self._clock.now())


class LoanAccountReferences:
    """Accounts' ``AccountReferences`` port: loans point at the account that pays."""

    def __init__(self, loans: LoanRepository) -> None:
        self._loans = loans

    def describe_use(self, account_id: int) -> str | None:
        return "a loan" if self._loans.account_in_use(account_id) else None
