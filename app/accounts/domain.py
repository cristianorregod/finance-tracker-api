"""Account domain model and the ports its use cases depend on.

Balances are never stored: they are computed from the account's movements.
"""

from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import Protocol

from app.core.dates import add_months, clamped_date
from app.core.text import words
from app.currencies.domain import Money

MAX_NAME_LENGTH = 60
MAX_INSTITUTION_LENGTH = 80
MAX_ICON_LENGTH = 50
MAX_COLOR_LENGTH = 32
MAX_ALIASES = 10
MAX_ALIAS_LENGTH = 40
# A shorter all-digit alias would be read as an amount ("45k almuerzo 45").
MIN_NUMERIC_ALIAS_LENGTH = 4


class AccountType(StrEnum):
    CHECKING = "checking"
    SAVINGS = "savings"
    CASH = "cash"
    DIGITAL_WALLET = "digital_wallet"
    INVESTMENT = "investment"
    # Money set aside for a purpose, e.g. a bank "pocket" for travel or emergencies.
    FUND = "fund"
    CREDIT_CARD = "credit_card"


class AccountKind(StrEnum):
    # Assets carry positive balances; liabilities (credit cards) negative ones.
    ASSET = "asset"
    LIABILITY = "liability"


LIABILITY_TYPES = frozenset({AccountType.CREDIT_CARD})


def kind_of(account_type: AccountType) -> AccountKind:
    return AccountKind.LIABILITY if account_type in LIABILITY_TYPES else AccountKind.ASSET


def normalize_name(name: str) -> str:
    """Key used for case-insensitive name uniqueness (Unicode-aware, unlike SQLite LOWER)."""
    return name.strip().casefold()


def normalize_alias(alias: str) -> str:
    """Stored form of an alias: lowercase words without accents or punctuation, so it can be
    matched against dictated text and Apple Pay card names ("Débito-1234" → "debito 1234")."""
    return " ".join(words(alias))


def last_statement_on(on: date, statement_day: int) -> date:
    """A card's most recent statement (cut-off) date on or before ``on``; a statement day past
    the end of a month falls on its last day."""
    statement = clamped_date(on.year, on.month, statement_day)
    return statement if statement <= on else add_months(statement, -1, day=statement_day)


def payment_due_after(statement_on: date, payment_due_day: int) -> date:
    """The first payment day strictly after a statement date (same month when the payment day
    comes later in the month, otherwise the next month)."""
    due = clamped_date(statement_on.year, statement_on.month, payment_due_day)
    return due if due > statement_on else add_months(due, 1, day=payment_due_day)


@dataclass(frozen=True, slots=True)
class AccountValues:
    """Validated account attributes, ready to persist."""

    name: str
    type: AccountType
    currency: str
    institution: str | None
    icon: str | None
    color: str | None
    include_in_net_worth: bool
    sort_order: int
    # Credit cards only. The limit is in minor units of the account currency.
    credit_limit: int | None
    statement_day: int | None
    payment_due_day: int | None
    # Normalized (see normalize_alias), unique among the user's accounts.
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Account:
    id: int
    user_id: int
    name: str
    type: AccountType
    currency: str
    institution: str | None
    icon: str | None
    color: str | None
    include_in_net_worth: bool
    is_archived: bool
    sort_order: int
    credit_limit: int | None
    statement_day: int | None
    payment_due_day: int | None
    created_at: datetime
    updated_at: datetime
    aliases: tuple[str, ...] = ()

    @property
    def kind(self) -> AccountKind:
        return kind_of(self.type)


class AccountRepository(Protocol):
    def get(self, user_id: int, account_id: int) -> Account | None:
        """The account if it exists and belongs to ``user_id``."""
        ...

    def list(self, user_id: int, *, include_archived: bool) -> list[Account]:
        """The user's accounts ordered by sort order, then name."""
        ...

    def name_taken(self, user_id: int, name: str, *, exclude_id: int | None = None) -> bool: ...

    def add(self, *, user_id: int, values: AccountValues, now: datetime) -> Account:
        """Persist a new account. Raises ConflictError if the name is already taken."""
        ...

    def update(self, account_id: int, *, values: AccountValues, now: datetime) -> Account:
        """Replace the attributes. Raises ConflictError if the name is already taken."""
        ...

    def set_archived(self, account_id: int, *, archived: bool, now: datetime) -> Account: ...

    def delete(self, account_id: int) -> None: ...


class AccountUsage(Protocol):
    def has_movements(self, account_id: int) -> bool:
        """Whether any transaction entry references the account."""
        ...


class OpeningBalanceRecorder(Protocol):
    def record_opening_balance(self, user_id: int, account_id: int, amount: Money) -> None:
        """Record the initial balance of a new account (an adjustment), in the same unit of
        work as the account."""
        ...


class AccountReferences(Protocol):
    """Planning records that point at accounts (fund links, goals, loans, recurrences)."""

    def describe_use(self, account_id: int) -> str | None:
        """What uses the account (e.g. "a goal"), or None when nothing does."""
        ...
