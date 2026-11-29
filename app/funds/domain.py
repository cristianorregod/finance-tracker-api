"""Fund links and the "available" money of a fund.

A fund account (money set aside, e.g. for groceries) can cover expense categories. Spending
in those categories comes out of the fund wherever it was paid, so the fund shows what is
really left (``available``) next to its balance; the difference is what the fund still owes
to the accounts that paid (``payable``), usually credit cards. See
docs/design/phase-5-planning.md (sections 2 and 3, and recipe 4.2).
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import Protocol

from app.transactions.domain import TransactionKind


@dataclass(frozen=True, slots=True)
class FundLink:
    id: int
    account_id: int
    category_id: int
    # Spending of the category comes out of the fund from this day on (inclusive).
    starts_on: date
    # Unlinking closes the link with that day (inclusive); the row is kept so past figures
    # never change.
    ends_on: date | None

    @property
    def is_open(self) -> bool:
        return self.ends_on is None

    def covers(self, day: date) -> bool:
        return self.starts_on <= day and (self.ends_on is None or day <= self.ends_on)


@dataclass(frozen=True, slots=True)
class LinkWindow:
    """Categories (a linked category, or a group and its categories) and the days they count
    for a fund."""

    category_ids: tuple[int, ...]
    starts_on: date
    ends_on: date | None


@dataclass(frozen=True, slots=True)
class FundEntry:
    """An entry of the fund account, with the other account of a transfer."""

    occurred_on: date
    kind: TransactionKind
    # Signed, in the fund currency (the base currency for funds with links).
    amount: int
    counterpart_account_id: int | None = None
    counterpart_is_card: bool = False


@dataclass(frozen=True, slots=True)
class LinkedSpending:
    """Spending in the fund's linked categories paid from another account, per day."""

    occurred_on: date
    account_id: int
    # Expenses minus refunds, in base minor units.
    amount: int


class EntryRole(StrEnum):
    # Transfers in, income, adjustments (±) and transfers out to asset accounts.
    CONTRIBUTION = "contribution"
    # Transfers to a credit card: they pay spending already deducted.
    CARD_PAYMENT = "card_payment"
    # Expenses and refunds paid from the fund itself.
    SPENDING = "spending"


def role_of(entry: FundEntry) -> EntryRole:
    if entry.kind in (TransactionKind.EXPENSE, TransactionKind.REFUND):
        return EntryRole.SPENDING
    if entry.kind is TransactionKind.TRANSFER and entry.amount < 0 and entry.counterpart_is_card:
        return EntryRole.CARD_PAYMENT
    return EntryRole.CONTRIBUTION


class FundLedgerView:
    """The fund's movements and its linked spending, with the figures of any day.

    available = balance before the first link + net contributions since then − spending of
    the fund since then (linked categories from any account, plus anything paid from the fund
    itself). Before the first link the available money is the balance.
    """

    def __init__(
        self,
        entries: Sequence[FundEntry],
        linked: Sequence[LinkedSpending],
        first_link_on: date,
    ) -> None:
        self._entries = entries
        self._linked = linked
        self._first = first_link_on

    def balance_on(self, day: date) -> int:
        return sum(entry.amount for entry in self._entries if entry.occurred_on <= day)

    def available_on(self, day: date) -> int:
        if day < self._first:
            return self.balance_on(day)
        opening = sum(entry.amount for entry in self._entries if entry.occurred_on < self._first)
        contributions = sum(
            entry.amount
            for entry in self._since_first(day)
            if role_of(entry) is EntryRole.CONTRIBUTION
        )
        return opening + contributions - self.spending_between(self._first, day)

    def spending_between(self, start: date, end: date) -> int:
        """Spending of the fund in ``start``..``end`` (never before the first link)."""
        start = max(start, self._first)
        own = sum(
            -entry.amount
            for entry in self._entries
            if start <= entry.occurred_on <= end and role_of(entry) is EntryRole.SPENDING
        )
        linked = sum(item.amount for item in self._linked if start <= item.occurred_on <= end)
        return own + linked

    def linked_with(self, account_id: int, until: date) -> int:
        """Linked spending paid with ``account_id`` up to ``until``."""
        return sum(
            item.amount
            for item in self._linked
            if item.account_id == account_id and item.occurred_on <= until
        )

    def payments_to(self, account_id: int, until: date) -> int:
        """Transfers from the fund to card ``account_id`` since the first link (positive)."""
        return sum(
            -entry.amount
            for entry in self._since_first(until)
            if role_of(entry) is EntryRole.CARD_PAYMENT
            and entry.counterpart_account_id == account_id
        )

    def card_ids(self, until: date) -> set[int]:
        """Cards with linked spending or payments from the fund."""
        paid = {
            entry.counterpart_account_id
            for entry in self._since_first(until)
            if role_of(entry) is EntryRole.CARD_PAYMENT and entry.counterpart_account_id
        }
        return paid | {item.account_id for item in self._linked if item.occurred_on <= until}

    def _since_first(self, until: date) -> Iterable[FundEntry]:
        return (entry for entry in self._entries if self._first <= entry.occurred_on <= until)


class FundLinkRepository(Protocol):
    def list_for_account(self, account_id: int) -> list[FundLink]:
        """Every link of the fund (closed ones included), oldest first."""
        ...

    def list_for_user(self, user_id: int) -> list[FundLink]: ...

    def add(
        self, user_id: int, *, account_id: int, category_id: int, starts_on: date, now: datetime
    ) -> FundLink: ...

    def set_end(self, link_id: int, *, ends_on: date | None, now: datetime) -> None:
        """Close a link on ``ends_on``, or reopen it with None."""
        ...

    def delete(self, link_id: int) -> None: ...

    def move_category(self, source_id: int, target_id: int, *, now: datetime) -> None:
        """Point the links of category ``source_id`` to ``target_id``."""
        ...

    def category_in_use(self, category_id: int) -> bool: ...

    def account_in_use(self, account_id: int) -> bool: ...


class FundLedger(Protocol):
    def fund_entries(self, account_id: int, until: date) -> list[FundEntry]:
        """Entries of the fund account dated on or before ``until``."""
        ...

    def linked_spending(
        self,
        user_id: int,
        windows: Sequence[LinkWindow],
        *,
        until: date,
        exclude_account_id: int,
    ) -> list[LinkedSpending]:
        """Spending (expenses minus refunds) in the windows' categories and days, up to
        ``until``, paid from any account but ``exclude_account_id``, per day and account."""
        ...
