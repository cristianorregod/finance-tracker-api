"""Transaction domain model and the ports its use cases depend on.

A transaction (header) touches one or two accounts through entries. Each entry holds a
signed amount in the account currency (``amount``) and in the user's base currency
(``amount_base``, frozen when written). Account balances are sums of entries.
"""

import base64
import binascii
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import Protocol

from app.core.errors import DomainValidationError

MAX_DESCRIPTION_LENGTH = 120
MAX_PAYEE_LENGTH = 120
MAX_NOTES_LENGTH = 2000
MAX_SOURCE_REF_LENGTH = 120
OPENING_BALANCE_DESCRIPTION = "Saldo inicial"


class TransactionKind(StrEnum):
    INCOME = "income"
    EXPENSE = "expense"
    REFUND = "refund"
    TRANSFER = "transfer"
    ADJUSTMENT = "adjustment"


# Kinds that require a category; transfers and adjustments never have one.
CATEGORIZED_KINDS = frozenset(
    {TransactionKind.INCOME, TransactionKind.EXPENSE, TransactionKind.REFUND}
)


class TransactionSource(StrEnum):
    MANUAL = "manual"
    QUICK_ENTRY = "quick_entry"
    API = "api"
    MIGRATION = "migration"
    # Confirmed occurrence of a recurrence; source_ref is "<recurrence id>:<due date>".
    RECURRENCE = "recurrence"


@dataclass(frozen=True, slots=True)
class Entry:
    id: int
    account_id: int
    # Currency of the account, which is also the currency of `amount`.
    currency: str
    amount: int
    amount_base: int


@dataclass(frozen=True, slots=True)
class EntryDraft:
    account_id: int
    amount: int
    amount_base: int


@dataclass(frozen=True, slots=True)
class TransactionDraft:
    """Validated header and entries, ready to persist."""

    kind: TransactionKind
    occurred_on: date
    description: str
    payee: str | None
    notes: str | None
    category_id: int | None
    source_ref: str | None
    entries: tuple[EntryDraft, ...]


@dataclass(frozen=True, slots=True)
class Transaction:
    id: int
    user_id: int
    kind: TransactionKind
    occurred_on: date
    description: str
    payee: str | None
    notes: str | None
    category_id: int | None
    group_id: str | None
    source: TransactionSource
    source_ref: str | None
    entries: tuple[Entry, ...]
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class Cursor:
    """Position after the last item of a page (pages are sorted by date desc, id desc)."""

    occurred_on: date
    id: int

    def encode(self) -> str:
        raw = f"{self.occurred_on.isoformat()}:{self.id}".encode()
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    @classmethod
    def decode(cls, value: str) -> "Cursor":
        try:
            padded = value + "=" * (-len(value) % 4)
            day, _, identifier = base64.urlsafe_b64decode(padded).decode("ascii").partition(":")
            return cls(occurred_on=date.fromisoformat(day), id=int(identifier))
        except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
            raise DomainValidationError("Invalid cursor") from exc


@dataclass(frozen=True, slots=True)
class TransactionFilters:
    start: date | None = None
    end: date | None = None
    account_id: int | None = None
    # A category and its children.
    category_ids: tuple[int, ...] | None = None
    kind: TransactionKind | None = None
    # Matched against description, payee and notes.
    text: str | None = None
    # Bounds on the absolute base-currency amount, in minor units.
    min_amount_base: int | None = None
    max_amount_base: int | None = None
    group_id: str | None = None


class TransactionRepository(Protocol):
    def get(self, user_id: int, transaction_id: int) -> Transaction | None:
        """The transaction if it exists and belongs to ``user_id``."""
        ...

    def add(
        self,
        *,
        user_id: int,
        draft: TransactionDraft,
        source: TransactionSource,
        group_id: str | None,
        now: datetime,
    ) -> Transaction: ...

    def replace(
        self, transaction_id: int, *, draft: TransactionDraft, now: datetime
    ) -> Transaction:
        """Overwrite the header and replace every entry."""
        ...

    def delete(self, transaction_ids: Sequence[int]) -> None: ...

    def ids_in_group(self, user_id: int, group_id: str) -> list[int]: ...

    def search(
        self, user_id: int, filters: TransactionFilters, *, after: Cursor | None, limit: int
    ) -> list[Transaction]:
        """Matching transactions by date desc, id desc, starting after ``after``."""
        ...

    def with_entries_in_currency(
        self, currency: str, start: date, end: date | None
    ) -> list[Transaction]:
        """Transactions of every user dated in the range with an entry in ``currency``."""
        ...

    def set_base_amounts(self, base_amounts: Mapping[int, int]) -> None:
        """Overwrite ``amount_base`` by entry id."""
        ...
