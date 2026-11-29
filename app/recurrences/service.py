"""Recurrence use cases: templates, and resolving their occurrences (confirm, link, skip).

Confirming is the only planning action that writes to the ledger: it creates the movement
with ``TransactionService`` (same rules as any movement) together with the occurrence, in one
unit of work.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import Any, Protocol

from app.accounts.domain import Account
from app.categories.domain import Category, CategoryKind
from app.core.clock import Clock, local_today
from app.core.errors import ConflictError, DomainValidationError, NotFoundError
from app.currencies.domain import Currency, Money, get_currency
from app.identity.domain import User
from app.loans.domain import Loan, installment_number, installments_due
from app.recurrences.domain import (
    DAYS_OF_MONTH_COUNT,
    MATCH_WINDOW_DAYS,
    MAX_NAME_LENGTH,
    Frequency,
    MatchCandidate,
    MatchCandidateReader,
    Occurrence,
    OccurrenceRepository,
    OccurrenceStatus,
    PendingOccurrence,
    Recurrence,
    RecurrenceKind,
    RecurrenceRepository,
    RecurrenceValues,
    Schedule,
    find_matches,
)
from app.reports.domain import CardStatement
from app.transactions.domain import (
    MAX_DESCRIPTION_LENGTH,
    MAX_PAYEE_LENGTH,
    Transaction,
    TransactionKind,
    TransactionSource,
)
from app.transactions.service import TransactionInput

RECURRENCE_NOT_FOUND_MESSAGE = "Recurrence not found"
OCCURRENCE_NOT_FOUND_MESSAGE = "This recurrence has no occurrence on that date"
# How far ahead the next occurrence of a template is looked for (a yearly one included).
NEXT_OCCURRENCE_HORIZON = timedelta(days=370)
# Pending occurrences are listed from this many days ago (older ones are dropped).
UPCOMING_LOOKBACK = timedelta(days=60)


class AccountReader(Protocol):
    def get(self, user_id: int, account_id: int) -> Account | None: ...


class CategoryReader(Protocol):
    def get(self, user_id: int, category_id: int) -> Category | None: ...


class LoanReader(Protocol):
    def get(self, user_id: int, loan_id: int) -> Loan | None: ...


class UserReader(Protocol):
    def get_by_id(self, user_id: int) -> User | None: ...


class CardStatementReader(Protocol):
    def card_statements(self, user_id: int) -> tuple[date, list[CardStatement]]:
        """Today and the estimated statement of every active credit card."""
        ...


class TransactionWriter(Protocol):
    """The ledger's ``TransactionService``."""

    def get_transaction(self, user_id: int, transaction_id: int) -> Transaction: ...

    def create_transaction(
        self, user_id: int, data: TransactionInput, *, source: TransactionSource
    ) -> Transaction: ...


@dataclass(frozen=True, slots=True)
class RecurrenceInput:
    """A template as clients send it (the amount as a decimal string in the account
    currency)."""

    name: str
    kind: RecurrenceKind
    amount: str
    account_id: int
    frequency: Frequency
    anchor_on: date
    to_account_id: int | None = None
    category_id: int | None = None
    description: str | None = None
    payee: str | None = None
    is_estimate: bool = False
    ends_on: date | None = None
    days_of_month: Sequence[int] = ()
    loan_id: int | None = None
    is_active: bool = True


@dataclass(frozen=True, slots=True)
class ConfirmInput:
    """How to resolve an occurrence: link an existing transaction, or create the movement
    with optional changes (amount and date are editable)."""

    transaction_id: int | None = None
    amount: str | None = None
    # Transfers between currencies only.
    to_amount: str | None = None
    # Defaults to the due date.
    occurred_on: date | None = None
    description: str | None = None
    notes: str | None = None


@dataclass(frozen=True, slots=True)
class RecurrenceView:
    recurrence: Recurrence
    currency: Currency
    # The first occurrence on or after today, if any.
    next_due_on: date | None


@dataclass(frozen=True, slots=True)
class ConfirmedOccurrence:
    occurrence: Occurrence
    transaction: Transaction


@dataclass(frozen=True, slots=True)
class UpcomingOccurrence:
    """A pending occurrence; overdue when its date passed."""

    recurrence: Recurrence
    due_on: date
    currency: Currency
    # A recorded transaction that looks like this occurrence ("Parece registrado").
    match: MatchCandidate | None
    # The loan of an installment.
    loan: Loan | None

    @property
    def installment_number(self) -> int | None:
        if self.loan is None:
            return None
        return installment_number(self.loan.first_due_on, self.due_on)


@dataclass(frozen=True, slots=True)
class UpcomingReport:
    today: date
    start: date
    end: date
    occurrences: tuple[UpcomingOccurrence, ...]
    # Estimated card statements with something due in the window.
    card_payments: tuple[CardStatement, ...]


def _optional_text(value: str | None, field: str, max_length: int) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if len(value) > max_length:
        raise DomainValidationError(f"{field} must be at most {max_length} characters")
    return value or None


def _schedule(data: RecurrenceInput) -> Schedule:
    count = DAYS_OF_MONTH_COUNT.get(data.frequency, 0)
    days = tuple(dict.fromkeys(data.days_of_month))
    if data.frequency is Frequency.MONTHLY and not days:
        days = (data.anchor_on.day,)
    if len(days) != count:
        if count == 0:
            raise DomainValidationError(f"days_of_month is not used by {data.frequency} templates")
        raise DomainValidationError(
            f"{data.frequency} templates need {count} different day(s) of the month"
        )
    if any(not 1 <= day <= 31 for day in days):
        raise DomainValidationError("Days of the month must be between 1 and 31")
    if data.ends_on is not None and data.ends_on < data.anchor_on:
        raise DomainValidationError("ends_on must be on or after anchor_on")
    return Schedule(
        frequency=data.frequency,
        anchor_on=data.anchor_on,
        ends_on=data.ends_on,
        days_of_month=tuple(sorted(days)),
    )


class RecurrenceService:
    def __init__(
        self,
        *,
        recurrences: RecurrenceRepository,
        occurrences: OccurrenceRepository,
        accounts: AccountReader,
        categories: CategoryReader,
        loans: LoanReader,
        transactions: TransactionWriter,
        users: UserReader,
        clock: Clock,
    ) -> None:
        self._recurrences = recurrences
        self._occurrences = occurrences
        self._accounts = accounts
        self._categories = categories
        self._loans = loans
        self._transactions = transactions
        self._users = users
        self._clock = clock

    # --- Templates -------------------------------------------------------------------------

    def list_recurrences(self, user_id: int) -> list[RecurrenceView]:
        today = self.today(user_id)
        return [
            self._view(user_id, recurrence, today)
            for recurrence in self._recurrences.list(user_id, active_only=False)
        ]

    def get_view(self, user_id: int, recurrence_id: int) -> RecurrenceView:
        return self._view(user_id, self._recurrence(user_id, recurrence_id), self.today(user_id))

    def create(self, user_id: int, data: RecurrenceInput) -> Recurrence:
        values = self._validate(user_id, data, current=None)
        return self._recurrences.add(user_id, values, now=self._clock.now())

    def update(self, user_id: int, recurrence_id: int, changes: Mapping[str, Any]) -> Recurrence:
        """Apply a partial update. Resolved occurrences stay as they are."""
        recurrence = self._recurrence(user_id, recurrence_id)
        values = recurrence.values
        account = self._account(user_id, values.account_id)
        current = RecurrenceInput(
            name=values.name,
            kind=values.kind,
            amount=Money(values.amount, get_currency(account.currency)).to_decimal_string(),
            account_id=values.account_id,
            frequency=values.schedule.frequency,
            anchor_on=values.schedule.anchor_on,
            to_account_id=values.to_account_id,
            category_id=values.category_id,
            description=values.description,
            payee=values.payee,
            is_estimate=values.is_estimate,
            ends_on=values.schedule.ends_on,
            days_of_month=values.schedule.days_of_month,
            loan_id=values.loan_id,
            is_active=values.is_active,
        )
        updated = self._validate(user_id, replace(current, **changes), current=recurrence)
        return self._recurrences.update(recurrence.id, updated, now=self._clock.now())

    def delete(self, user_id: int, recurrence_id: int) -> None:
        """Delete the template and its occurrences; the movements it created stay."""
        self._recurrences.delete(self._recurrence(user_id, recurrence_id).id)

    def create_for_loan(self, user_id: int, loan: Loan) -> Recurrence:
        """ "Agregar a próximos pagos": a monthly expense template for the loan's installments,
        from the first one due on or after today to the last one."""
        if loan.account_id is None:
            raise DomainValidationError("Set the account that pays the loan first")
        account = self._account(user_id, loan.account_id)
        base = self.base_currency(user_id)
        if account.currency != base.code:
            raise DomainValidationError(
                f"The account that pays the loan must be in the base currency ({base.code})"
            )
        today = self.today(user_id)
        paid = installments_due(loan.first_due_on, loan.installments_total, today)
        if paid > 0 and loan.due_on(paid) == today:
            paid -= 1
        if paid >= loan.installments_total:
            raise DomainValidationError("Every installment of this loan is already due")
        return self.create(
            user_id,
            RecurrenceInput(
                name=loan.name,
                kind=RecurrenceKind.EXPENSE,
                amount=Money(loan.installment_amount, base).to_decimal_string(),
                account_id=account.id,
                category_id=loan.category_id,
                frequency=Frequency.MONTHLY,
                days_of_month=(loan.first_due_on.day,),
                anchor_on=loan.due_on(paid + 1),
                ends_on=loan.last_due_on,
                loan_id=loan.id,
            ),
        )

    def recurrence_ids_by_loan(self, user_id: int) -> dict[int, int]:
        """Loans' ``LoanRecurrences`` port."""
        return self._recurrences.ids_by_loan(user_id)

    # --- Occurrences -----------------------------------------------------------------------

    def confirm(
        self, user_id: int, recurrence_id: int, due_on: date, data: ConfirmInput
    ) -> ConfirmedOccurrence:
        """Resolve an occurrence with a movement: link ``data.transaction_id`` ("Es este"),
        or create the movement (``source=recurrence``). A resolved occurrence answers 409."""
        recurrence = self._unresolved(user_id, recurrence_id, due_on)
        if data.transaction_id is not None:
            changes = (data.amount, data.to_amount, data.occurred_on, data.description, data.notes)
            if any(value is not None for value in changes):
                raise DomainValidationError(
                    "Link an existing transaction or create one with changes, not both"
                )
            transaction = self._transactions.get_transaction(user_id, data.transaction_id)
            if transaction.kind.value != recurrence.values.kind.value:
                raise DomainValidationError(
                    f"A {recurrence.values.kind} recurrence cannot be linked to a "
                    f"{transaction.kind} transaction"
                )
            if self._occurrences.is_linked(transaction.id):
                raise ConflictError("This transaction already belongs to another occurrence")
        else:
            transaction = self._transactions.create_transaction(
                user_id,
                self._transaction_input(user_id, recurrence, due_on, data),
                source=TransactionSource.RECURRENCE,
            )
        occurrence = self._occurrences.add(
            user_id,
            Occurrence(
                recurrence_id=recurrence.id,
                due_on=due_on,
                status=OccurrenceStatus.CONFIRMED,
                transaction_id=transaction.id,
            ),
            now=self._clock.now(),
        )
        return ConfirmedOccurrence(occurrence=occurrence, transaction=transaction)

    def skip(self, user_id: int, recurrence_id: int, due_on: date) -> Occurrence:
        recurrence = self._unresolved(user_id, recurrence_id, due_on)
        return self._occurrences.add(
            user_id,
            Occurrence(
                recurrence_id=recurrence.id,
                due_on=due_on,
                status=OccurrenceStatus.SKIPPED,
                transaction_id=None,
            ),
            now=self._clock.now(),
        )

    def undo(self, user_id: int, recurrence_id: int, due_on: date) -> None:
        """Make a resolved occurrence pending again. A linked or created movement stays in
        the ledger (delete the movement instead to undo a confirmation completely)."""
        recurrence = self._recurrence(user_id, recurrence_id)
        if self._occurrences.get(recurrence.id, due_on) is None:
            raise NotFoundError("This occurrence is not resolved")
        self._occurrences.delete(recurrence.id, due_on)

    def today(self, user_id: int) -> date:
        return local_today(self._clock, self._user(user_id).timezone)

    def base_currency(self, user_id: int) -> Currency:
        return get_currency(self._user(user_id).base_currency)

    # --- Helpers ---------------------------------------------------------------------------

    def _view(self, user_id: int, recurrence: Recurrence, today: date) -> RecurrenceView:
        upcoming = recurrence.schedule.dates_between(today, today + NEXT_OCCURRENCE_HORIZON)
        account = self._account(user_id, recurrence.values.account_id)
        return RecurrenceView(
            recurrence=recurrence,
            currency=get_currency(account.currency),
            next_due_on=upcoming[0] if upcoming else None,
        )

    def _unresolved(self, user_id: int, recurrence_id: int, due_on: date) -> Recurrence:
        recurrence = self._recurrence(user_id, recurrence_id)
        if not recurrence.schedule.occurs_on(due_on):
            raise NotFoundError(OCCURRENCE_NOT_FOUND_MESSAGE)
        resolved = self._occurrences.get(recurrence.id, due_on)
        if resolved is not None:
            raise ConflictError(f"This occurrence is already {resolved.status}")
        return recurrence

    def _transaction_input(
        self, user_id: int, recurrence: Recurrence, due_on: date, data: ConfirmInput
    ) -> TransactionInput:
        values = recurrence.values
        account = self._account(user_id, values.account_id)
        common: dict[str, Any] = {
            "kind": TransactionKind(values.kind.value),
            "amount": data.amount
            or Money(values.amount, get_currency(account.currency)).to_decimal_string(),
            "description": data.description or values.description or values.name,
            "occurred_on": data.occurred_on or due_on,
            "payee": values.payee,
            "notes": data.notes,
            "source_ref": f"{recurrence.id}:{due_on.isoformat()}",
        }
        if values.kind is RecurrenceKind.TRANSFER:
            return TransactionInput(
                **common,
                from_account_id=values.account_id,
                to_account_id=values.to_account_id,
                to_amount=data.to_amount,
            )
        if data.to_amount is not None:
            raise DomainValidationError("to_amount is only used by transfers")
        return TransactionInput(
            **common, account_id=values.account_id, category_id=values.category_id
        )

    def _validate(
        self, user_id: int, data: RecurrenceInput, *, current: Recurrence | None
    ) -> RecurrenceValues:
        name = data.name.strip()
        if not name or len(name) > MAX_NAME_LENGTH:
            raise DomainValidationError(f"Name must be between 1 and {MAX_NAME_LENGTH} characters")
        kept_accounts: set[int] = set()
        kept_category = None
        if current is not None:
            kept_accounts = {current.values.account_id, current.values.to_account_id or 0}
            kept_category = current.values.category_id
        account = self._usable_account(user_id, data.account_id, kept_accounts)
        to_account_id = None
        category_id = None
        if data.kind is RecurrenceKind.TRANSFER:
            if data.category_id is not None:
                raise DomainValidationError("Transfers have no category")
            if data.to_account_id is None:
                raise DomainValidationError("to_account_id is required for transfers")
            if data.to_account_id == account.id:
                raise DomainValidationError("A transfer needs two different accounts")
            to_account_id = self._usable_account(user_id, data.to_account_id, kept_accounts).id
        else:
            if data.to_account_id is not None:
                raise DomainValidationError("to_account_id is only used by transfers")
            if data.category_id is None:
                raise DomainValidationError(f"category_id is required for {data.kind} templates")
            category_id = self._category(user_id, data, kept_category).id
        amount = Money.parse(data.amount, get_currency(account.currency))
        if amount.amount <= 0:
            raise DomainValidationError("amount must be greater than zero")
        loan_id = None
        if data.loan_id is not None:
            loan = self._loans.get(user_id, data.loan_id)
            if loan is None:
                raise NotFoundError("Loan not found")
            if data.kind is not RecurrenceKind.EXPENSE:
                raise DomainValidationError("A loan installment is an expense")
            other = self._recurrences.for_loan(loan.id)
            if other is not None and (current is None or other.id != current.id):
                raise ConflictError("This loan already has a recurrence")
            loan_id = loan.id
        return RecurrenceValues(
            name=name,
            kind=data.kind,
            amount=amount.amount,
            is_estimate=data.is_estimate,
            account_id=account.id,
            to_account_id=to_account_id,
            category_id=category_id,
            description=_optional_text(data.description, "description", MAX_DESCRIPTION_LENGTH),
            payee=_optional_text(data.payee, "payee", MAX_PAYEE_LENGTH),
            schedule=_schedule(data),
            loan_id=loan_id,
            is_active=data.is_active,
        )

    def _usable_account(self, user_id: int, account_id: int, kept: set[int]) -> Account:
        account = self._account(user_id, account_id)
        if account.is_archived and account.id not in kept:
            raise DomainValidationError(f"Account {account.name!r} is archived")
        return account

    def _category(self, user_id: int, data: RecurrenceInput, kept: int | None) -> Category:
        assert data.category_id is not None
        category = self._categories.get(user_id, data.category_id)
        if category is None:
            raise NotFoundError("Category not found")
        if category.is_archived and category.id != kept:
            raise DomainValidationError(f"Category {category.name!r} is archived")
        expected = (
            CategoryKind.INCOME if data.kind is RecurrenceKind.INCOME else CategoryKind.EXPENSE
        )
        if category.kind is not expected:
            raise DomainValidationError(f"{data.kind} templates need an {expected} category")
        return category

    def _recurrence(self, user_id: int, recurrence_id: int) -> Recurrence:
        recurrence = self._recurrences.get(user_id, recurrence_id)
        if recurrence is None:
            raise NotFoundError(RECURRENCE_NOT_FOUND_MESSAGE)
        return recurrence

    def _account(self, user_id: int, account_id: int) -> Account:
        account = self._accounts.get(user_id, account_id)
        if account is None:
            raise NotFoundError("Account not found")
        return account

    def _user(self, user_id: int) -> User:
        user = self._users.get_by_id(user_id)
        if user is None:
            raise NotFoundError("User not found")
        return user


class RecurrenceCategoryReferences:
    """Categories' ``CategoryReferences`` port: templates point at categories."""

    def __init__(self, *, recurrences: RecurrenceRepository, clock: Clock) -> None:
        self._recurrences = recurrences
        self._clock = clock

    def describe_use(self, category_id: int) -> str | None:
        return "a recurrence" if self._recurrences.category_in_use(category_id) else None

    def reassign(self, user_id: int, source_id: int, target_id: int) -> None:
        self._recurrences.move_category(source_id, target_id, now=self._clock.now())


class RecurrenceAccountReferences:
    """Accounts' ``AccountReferences`` port: templates point at accounts."""

    def __init__(self, recurrences: RecurrenceRepository) -> None:
        self._recurrences = recurrences

    def describe_use(self, account_id: int) -> str | None:
        return "a recurrence" if self._recurrences.account_in_use(account_id) else None


class UpcomingService:
    """Upcoming payments by date: pending occurrences (from 60 days ago, so overdue ones show
    first) with a possible match, and the estimated card payments."""

    def __init__(
        self,
        *,
        recurrences: RecurrenceRepository,
        occurrences: OccurrenceRepository,
        candidates: MatchCandidateReader,
        accounts: AccountReader,
        loans: LoanReader,
        cards: CardStatementReader,
        users: UserReader,
        clock: Clock,
    ) -> None:
        self._recurrences = recurrences
        self._occurrences = occurrences
        self._candidates = candidates
        self._accounts = accounts
        self._loans = loans
        self._cards = cards
        self._users = users
        self._clock = clock

    def upcoming(self, user_id: int, days: int) -> UpcomingReport:
        user = self._users.get_by_id(user_id)
        if user is None:
            raise NotFoundError("User not found")
        today = local_today(self._clock, user.timezone)
        start, end = today - UPCOMING_LOOKBACK, today + timedelta(days=days)
        templates = self._recurrences.list(user_id, active_only=True)
        resolved = {
            (occurrence.recurrence_id, occurrence.due_on)
            for occurrence in self._occurrences.between(
                [template.id for template in templates], start, end
            )
        }
        pending = [
            PendingOccurrence(recurrence=template, due_on=due_on)
            for template in templates
            for due_on in template.schedule.dates_between(start, end)
            if (template.id, due_on) not in resolved
        ]
        window = timedelta(days=MATCH_WINDOW_DAYS)
        matches = find_matches(
            pending, self._candidates.unlinked_between(user_id, start - window, end + window)
        )
        occurrences = []
        for item in sorted(pending, key=lambda entry: (entry.due_on, entry.recurrence.values.name)):
            values = item.recurrence.values
            account = self._accounts.get(user_id, values.account_id)
            loan = self._loans.get(user_id, values.loan_id) if values.loan_id else None
            occurrences.append(
                UpcomingOccurrence(
                    recurrence=item.recurrence,
                    due_on=item.due_on,
                    currency=get_currency(account.currency if account else user.base_currency),
                    match=matches.get((item.recurrence.id, item.due_on)),
                    loan=loan,
                )
            )
        _, statements = self._cards.card_statements(user_id)
        card_payments = tuple(
            statement
            for statement in statements
            if statement.due_on is not None
            and start <= statement.due_on <= end
            and statement.amount_due.amount > 0
        )
        return UpcomingReport(
            today=today,
            start=start,
            end=end,
            occurrences=tuple(occurrences),
            card_payments=card_payments,
        )
