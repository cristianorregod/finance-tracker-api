"""Transaction use cases: the rules per kind, base-currency amounts and the ledger queries."""

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from app.accounts.domain import Account
from app.categories.domain import Category, CategoryKind
from app.core.clock import Clock
from app.core.errors import DomainError, DomainValidationError, NotFoundError
from app.currencies.domain import Currency, Money, get_currency
from app.currencies.service import ExchangeRateService
from app.identity.domain import User
from app.transactions.domain import (
    MAX_DESCRIPTION_LENGTH,
    MAX_NOTES_LENGTH,
    MAX_PAYEE_LENGTH,
    MAX_SOURCE_REF_LENGTH,
    OPENING_BALANCE_DESCRIPTION,
    Cursor,
    EntryDraft,
    Transaction,
    TransactionDraft,
    TransactionFilters,
    TransactionKind,
    TransactionRepository,
    TransactionSource,
)

TRANSACTION_NOT_FOUND_MESSAGE = "Transaction not found"
MAX_PAGE_SIZE = 100

# Kind-specific fields: which ones each kind requires and which ones it accepts.
_REQUIRED_FIELDS: dict[TransactionKind, tuple[str, ...]] = {
    TransactionKind.INCOME: ("account_id", "category_id"),
    TransactionKind.EXPENSE: ("account_id", "category_id"),
    TransactionKind.REFUND: ("account_id", "category_id"),
    TransactionKind.TRANSFER: ("from_account_id", "to_account_id"),
    TransactionKind.ADJUSTMENT: ("account_id",),
}
_OPTIONAL_FIELDS: dict[TransactionKind, tuple[str, ...]] = {
    TransactionKind.TRANSFER: ("to_amount",)
}
_KIND_FIELDS = ("account_id", "category_id", "from_account_id", "to_account_id", "to_amount")


@dataclass(frozen=True, slots=True)
class TransactionInput:
    """The simple shape clients send. Amounts are decimal strings.

    - income / expense / refund: ``account_id``, ``category_id`` and a positive ``amount``.
    - transfer: ``from_account_id``, ``to_account_id``, a positive ``amount`` (leaving the
      source account) and ``to_amount`` (required when the currencies differ).
    - adjustment: ``account_id`` and a signed, non-zero ``amount``.
    """

    kind: TransactionKind
    amount: str
    description: str
    occurred_on: date | None = None
    account_id: int | None = None
    category_id: int | None = None
    from_account_id: int | None = None
    to_account_id: int | None = None
    to_amount: str | None = None
    payee: str | None = None
    notes: str | None = None
    source_ref: str | None = None


class AccountReader(Protocol):
    def get(self, user_id: int, account_id: int) -> Account | None: ...


class CategoryReader(Protocol):
    def get(self, user_id: int, category_id: int) -> Category | None: ...

    def children_of(self, category_id: int) -> list[Category]: ...


class UserReader(Protocol):
    def get_by_id(self, user_id: int) -> User | None: ...


def _required_text(value: str, field: str, max_length: int) -> str:
    value = value.strip()
    if not value or len(value) > max_length:
        raise DomainValidationError(f"{field} must be between 1 and {max_length} characters")
    return value


def _optional_text(value: str | None, field: str, max_length: int) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if len(value) > max_length:
        raise DomainValidationError(f"{field} must be at most {max_length} characters")
    return value or None


def _positive(value: str, currency: Currency, field: str) -> Money:
    money = Money.parse(value, currency)
    if money.amount <= 0:
        raise DomainValidationError(f"{field} must be greater than zero")
    return money


def _amount_bound(value: str | None, base: Currency, field: str) -> int | None:
    if value is None:
        return None
    amount = Money.parse(value, base).amount
    if amount < 0:
        raise DomainValidationError(f"{field} must not be negative")
    return amount


def _check_fields(data: TransactionInput) -> None:
    kind = data.kind
    allowed = (*_REQUIRED_FIELDS[kind], *_OPTIONAL_FIELDS.get(kind, ()))
    for field in _KIND_FIELDS:
        if field not in allowed and getattr(data, field) is not None:
            raise DomainValidationError(f"{field} is not allowed for {kind} transactions")
    for field in _REQUIRED_FIELDS[kind]:
        if getattr(data, field) is None:
            raise DomainValidationError(f"{field} is required for {kind} transactions")


def _input_from(transaction: Transaction) -> TransactionInput:
    """The simple shape of a stored transaction, so a partial update can be re-validated."""
    common: dict[str, Any] = {
        "kind": transaction.kind,
        "description": transaction.description,
        "occurred_on": transaction.occurred_on,
        "payee": transaction.payee,
        "notes": transaction.notes,
        "source_ref": transaction.source_ref,
    }
    if transaction.kind is TransactionKind.TRANSFER:
        outgoing = next(entry for entry in transaction.entries if entry.amount < 0)
        incoming = next(entry for entry in transaction.entries if entry.amount > 0)
        to_amount = None
        if incoming.currency != outgoing.currency:
            to_amount = Money(incoming.amount, get_currency(incoming.currency)).to_decimal_string()
        return TransactionInput(
            **common,
            amount=Money(-outgoing.amount, get_currency(outgoing.currency)).to_decimal_string(),
            from_account_id=outgoing.account_id,
            to_account_id=incoming.account_id,
            to_amount=to_amount,
        )
    (entry,) = transaction.entries
    amount = entry.amount if transaction.kind is TransactionKind.ADJUSTMENT else abs(entry.amount)
    return TransactionInput(
        **common,
        amount=Money(amount, get_currency(entry.currency)).to_decimal_string(),
        account_id=entry.account_id,
        category_id=transaction.category_id,
    )


class TransactionService:
    def __init__(
        self,
        *,
        transactions: TransactionRepository,
        accounts: AccountReader,
        categories: CategoryReader,
        users: UserReader,
        rates: ExchangeRateService,
        clock: Clock,
    ) -> None:
        self._transactions = transactions
        self._accounts = accounts
        self._categories = categories
        self._users = users
        self._rates = rates
        self._clock = clock

    def base_currency(self, user_id: int) -> Currency:
        return get_currency(self._user(user_id).base_currency)

    def get_transaction(self, user_id: int, transaction_id: int) -> Transaction:
        transaction = self._transactions.get(user_id, transaction_id)
        if transaction is None:
            raise NotFoundError(TRANSACTION_NOT_FOUND_MESSAGE)
        return transaction

    def create_transaction(
        self,
        user_id: int,
        data: TransactionInput,
        *,
        source: TransactionSource = TransactionSource.MANUAL,
    ) -> Transaction:
        draft = self._draft(self._user(user_id), data)
        return self._transactions.add(
            user_id=user_id, draft=draft, source=source, group_id=None, now=self._clock.now()
        )

    def create_batch(
        self,
        user_id: int,
        items: Sequence[TransactionInput],
        *,
        source: TransactionSource = TransactionSource.MANUAL,
    ) -> tuple[str, list[Transaction]]:
        """Create every transaction or none, all sharing a new ``group_id`` (e.g. a purchase
        split across categories)."""
        user = self._user(user_id)
        group_id = str(uuid.uuid4())
        now = self._clock.now()
        created = []
        for position, item in enumerate(items, start=1):
            try:
                draft = self._draft(user, item)
            except DomainError as exc:
                raise type(exc)(f"Transaction {position}: {exc.message}") from exc
            created.append(
                self._transactions.add(
                    user_id=user_id, draft=draft, source=source, group_id=group_id, now=now
                )
            )
        return group_id, created

    def update_transaction(
        self, user_id: int, transaction_id: int, changes: Mapping[str, Any]
    ) -> Transaction:
        """Apply a partial update and recompute the entries. The kind never changes."""
        transaction = self.get_transaction(user_id, transaction_id)
        data = replace(_input_from(transaction), **changes)
        draft = self._draft(self._user(user_id), data, existing=transaction)
        return self._transactions.replace(transaction.id, draft=draft, now=self._clock.now())

    def delete_transaction(
        self, user_id: int, transaction_id: int, *, delete_group: bool = False
    ) -> None:
        transaction = self.get_transaction(user_id, transaction_id)
        ids = [transaction.id]
        if delete_group and transaction.group_id is not None:
            ids = self._transactions.ids_in_group(user_id, transaction.group_id)
        self._transactions.delete(ids)

    def search(
        self,
        user_id: int,
        *,
        start: date | None = None,
        end: date | None = None,
        account_id: int | None = None,
        category_id: int | None = None,
        kind: TransactionKind | None = None,
        text: str | None = None,
        min_amount: str | None = None,
        max_amount: str | None = None,
        group_id: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> tuple[list[Transaction], str | None]:
        """A page of matching transactions and the cursor of the next page (None at the end).

        ``category_id`` includes its child categories. Amount bounds apply to the absolute
        amount in the user's base currency.
        """
        if start is not None and end is not None and start > end:
            raise DomainValidationError("'from' must be on or before 'to'")
        if not 1 <= limit <= MAX_PAGE_SIZE:
            raise DomainValidationError(f"limit must be between 1 and {MAX_PAGE_SIZE}")
        base = self.base_currency(user_id)
        category_ids = None
        if category_id is not None:
            children = self._categories.children_of(category_id)
            category_ids = (category_id, *(child.id for child in children))
        filters = TransactionFilters(
            start=start,
            end=end,
            account_id=account_id,
            category_ids=category_ids,
            kind=kind,
            text=(text or "").strip() or None,
            min_amount_base=_amount_bound(min_amount, base, "min_amount"),
            max_amount_base=_amount_bound(max_amount, base, "max_amount"),
            group_id=group_id,
        )
        after = Cursor.decode(cursor) if cursor else None
        found = self._transactions.search(user_id, filters, after=after, limit=limit + 1)
        page = found[:limit]
        next_cursor = None
        if len(found) > limit:
            last = page[-1]
            next_cursor = Cursor(occurred_on=last.occurred_on, id=last.id).encode()
        return page, next_cursor

    def record_opening_balance(self, user_id: int, account_id: int, amount: Money) -> None:
        """Accounts' ``OpeningBalanceRecorder``: an adjustment dated today."""
        self.create_transaction(
            user_id,
            TransactionInput(
                kind=TransactionKind.ADJUSTMENT,
                amount=amount.to_decimal_string(),
                description=OPENING_BALANCE_DESCRIPTION,
                account_id=account_id,
            ),
        )

    def recalculate_base_amounts(self, currency: str, start: date, end: date | None) -> int:
        """Recompute ``amount_base`` of every user's entries in ``currency`` dated in the range
        (e.g. after correcting a past rate). Returns how many transactions changed."""
        base_currencies: dict[int, Currency] = {}
        changed = 0
        for transaction in self._transactions.with_entries_in_currency(currency, start, end):
            if transaction.user_id not in base_currencies:
                base_currencies[transaction.user_id] = self.base_currency(transaction.user_id)
            amounts = [
                Money(entry.amount, get_currency(entry.currency)) for entry in transaction.entries
            ]
            base_amounts = self._base_amounts(
                transaction.kind,
                amounts,
                base_currencies[transaction.user_id],
                transaction.occurred_on,
            )
            updates = {
                entry.id: amount_base
                for entry, amount_base in zip(transaction.entries, base_amounts, strict=True)
                if entry.amount_base != amount_base
            }
            if updates:
                self._transactions.set_base_amounts(updates)
                changed += 1
        return changed

    # --- Rules --------------------------------------------------------------------------

    def _draft(
        self, user: User, data: TransactionInput, *, existing: Transaction | None = None
    ) -> TransactionDraft:
        _check_fields(data)
        description = _required_text(data.description, "description", MAX_DESCRIPTION_LENGTH)
        occurred_on = data.occurred_on or self._today(user)
        base = get_currency(user.base_currency)
        # Archived accounts and categories accept no new movements, but a transaction that
        # already uses them can still be edited.
        kept_accounts = {entry.account_id for entry in existing.entries} if existing else set()
        kept_category = existing.category_id if existing else None

        category_id = None
        if data.kind is TransactionKind.TRANSFER:
            assert data.from_account_id is not None and data.to_account_id is not None
            if data.from_account_id == data.to_account_id:
                raise DomainValidationError("A transfer needs two different accounts")
            source = self._usable_account(user.id, data.from_account_id, kept_accounts)
            target = self._usable_account(user.id, data.to_account_id, kept_accounts)
            amounts = list(self._transfer_amounts(data, source, target))
            account_ids = [source.id, target.id]
        else:
            assert data.account_id is not None
            account = self._usable_account(user.id, data.account_id, kept_accounts)
            currency = get_currency(account.currency)
            if data.kind is TransactionKind.ADJUSTMENT:
                money = Money.parse(data.amount, currency)
                if money.amount == 0:
                    raise DomainValidationError("amount must not be zero")
            else:
                assert data.category_id is not None
                money = _positive(data.amount, currency, "amount")
                if data.kind is TransactionKind.EXPENSE:
                    money = -money
                category_id = self._category_for(user.id, data, kept_category).id
            amounts = [money]
            account_ids = [account.id]

        base_amounts = self._base_amounts(data.kind, amounts, base, occurred_on)
        entries = tuple(
            EntryDraft(account_id=account_id, amount=money.amount, amount_base=amount_base)
            for account_id, money, amount_base in zip(
                account_ids, amounts, base_amounts, strict=True
            )
        )
        return TransactionDraft(
            kind=data.kind,
            occurred_on=occurred_on,
            description=description,
            payee=_optional_text(data.payee, "payee", MAX_PAYEE_LENGTH),
            notes=_optional_text(data.notes, "notes", MAX_NOTES_LENGTH),
            category_id=category_id,
            source_ref=_optional_text(data.source_ref, "source_ref", MAX_SOURCE_REF_LENGTH),
            entries=entries,
        )

    def _transfer_amounts(
        self, data: TransactionInput, source: Account, target: Account
    ) -> tuple[Money, Money]:
        """Signed amounts of the outgoing and incoming entries."""
        outgoing = _positive(data.amount, get_currency(source.currency), "amount")
        target_currency = get_currency(target.currency)
        if target_currency == outgoing.currency:
            to_amount = data.to_amount
            if (
                to_amount is not None
                and _positive(to_amount, target_currency, "to_amount") != outgoing
            ):
                raise DomainValidationError(
                    "to_amount must equal amount when both accounts use the same currency"
                )
            incoming = outgoing
        else:
            if data.to_amount is None:
                raise DomainValidationError(
                    "to_amount is required when the accounts use different currencies"
                )
            incoming = _positive(data.to_amount, target_currency, "to_amount")
        return -outgoing, incoming

    def _base_amounts(
        self, kind: TransactionKind, amounts: Sequence[Money], base: Currency, on: date
    ) -> list[int]:
        """Signed base-currency amounts for the entries.

        A transfer stays neutral in the base currency. When one leg is in the base currency,
        the other takes its amount (the rate actually paid); otherwise the outgoing amount is
        converted with the rate valid on ``on``.
        """
        if kind is not TransactionKind.TRANSFER:
            return [self._rates.convert(money, base, on).amount for money in amounts]
        outgoing = next(money for money in amounts if money.amount < 0)
        incoming = next(money for money in amounts if money.amount > 0)
        if outgoing.currency == base:
            value = -outgoing.amount
        elif incoming.currency == base:
            value = incoming.amount
        else:
            value = self._rates.convert(-outgoing, base, on).amount
        return [-value if money.amount < 0 else value for money in amounts]

    def _usable_account(self, user_id: int, account_id: int, kept: set[int]) -> Account:
        account = self._accounts.get(user_id, account_id)
        if account is None:
            raise NotFoundError("Account not found")
        if account.is_archived and account.id not in kept:
            raise DomainValidationError(
                f"Account {account.name!r} is archived and accepts no new movements"
            )
        return account

    def _category_for(self, user_id: int, data: TransactionInput, kept: int | None) -> Category:
        assert data.category_id is not None
        category = self._categories.get(user_id, data.category_id)
        if category is None:
            raise NotFoundError("Category not found")
        if category.is_archived and category.id != kept:
            raise DomainValidationError(
                f"Category {category.name!r} is archived and accepts no new movements"
            )
        expected = (
            CategoryKind.INCOME if data.kind is TransactionKind.INCOME else CategoryKind.EXPENSE
        )
        if category.kind is not expected:
            raise DomainValidationError(f"{data.kind} transactions need an {expected} category")
        return category

    def _user(self, user_id: int) -> User:
        user = self._users.get_by_id(user_id)
        if user is None:
            raise NotFoundError("User not found")
        return user

    def _today(self, user: User) -> date:
        return self._clock.now().astimezone(ZoneInfo(user.timezone)).date()
