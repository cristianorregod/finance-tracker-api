"""Fund use cases: the categories a fund covers and its available money. Every operation is
scoped to the calling user."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Protocol

from app.accounts.domain import Account, AccountType, last_statement_on
from app.budgets.domain import LineFund, Period
from app.categories.domain import Category, CategoryKind
from app.core.clock import Clock
from app.core.errors import ConflictError, DomainValidationError, NotFoundError
from app.funds.domain import (
    FundEntry,
    FundLedger,
    FundLedgerView,
    FundLink,
    FundLinkRepository,
    LinkWindow,
)
from app.identity.domain import User


class AccountReader(Protocol):
    def get(self, user_id: int, account_id: int) -> Account | None: ...

    def list(self, user_id: int, *, include_archived: bool) -> list[Account]: ...


class CategoryLister(Protocol):
    def list_for_user(self, user_id: int) -> list[Category]: ...


class UserReader(Protocol):
    def get_by_id(self, user_id: int) -> User | None: ...


class PeriodCalendar(Protocol):
    """Budget periods (implemented by the budgets module)."""

    def today(self, user_id: int) -> date: ...

    def period_on(self, user_id: int, on: date) -> Period: ...


@dataclass(frozen=True, slots=True)
class FundCategory:
    link: FundLink
    category: Category


@dataclass(frozen=True, slots=True)
class CardShare:
    """What the fund owes a credit card for linked spending paid with it."""

    account: Account
    # Last statement on or before the report date; None when the card has no statement day.
    statement_on: date | None
    # Linked spending up to the statement minus the fund's payments to the card (never
    # negative): what to transfer from the fund when paying that statement.
    statement_payable: int
    # Linked spending with the card minus the fund's payments to it.
    payable: int


@dataclass(frozen=True, slots=True)
class FundPeriodView:
    """The budget period of a fund: it starts from the available money (not the balance), so
    purchases paid in the next period never vanish."""

    starts_on: date
    ends_on: date
    available_at_start: int
    contributions: int
    spending: int
    available: int


@dataclass(frozen=True, slots=True)
class FundStatus:
    account: Account
    # In the account currency, as of the report date.
    balance: int
    # Whether the fund ever covered categories; without links it only shows its balance.
    has_links: bool
    # Links that cover the report date.
    categories: tuple[FundCategory, ...]
    available: int | None
    # Balance − available: linked spending paid by other accounts minus card payments.
    payable: int | None
    cards: tuple[CardShare, ...]
    period: FundPeriodView | None

    @property
    def overpaid(self) -> bool:
        """The fund paid cards more than the linked spending it owed them."""
        return self.payable is not None and self.payable < 0


@dataclass(frozen=True, slots=True)
class FundAvailability:
    account: Account
    available: int


@dataclass(frozen=True, slots=True)
class FundsReport:
    on: date
    period: Period
    funds: tuple[FundStatus, ...]


def _children(categories: dict[int, Category]) -> dict[int, list[int]]:
    children: dict[int, list[int]] = {}
    for category in categories.values():
        if category.parent_id is not None:
            children.setdefault(category.parent_id, []).append(category.id)
    return children


def _family(category_id: int, categories: dict[int, Category]) -> set[int]:
    """A category with its group, or a group with its categories: the categories a link on
    ``category_id`` competes with."""
    family = {category_id}
    parent_id = categories[category_id].parent_id
    if parent_id is not None:
        family.add(parent_id)
    family.update(c.id for c in categories.values() if c.parent_id == category_id)
    return family


def _windows(links: Sequence[FundLink], categories: dict[int, Category]) -> list[LinkWindow]:
    children = _children(categories)
    return [
        LinkWindow(
            category_ids=(link.category_id, *children.get(link.category_id, ())),
            starts_on=link.starts_on,
            ends_on=link.ends_on,
        )
        for link in links
    ]


class FundLinkService:
    def __init__(
        self,
        *,
        links: FundLinkRepository,
        accounts: AccountReader,
        categories: CategoryLister,
        users: UserReader,
        calendar: PeriodCalendar,
        clock: Clock,
    ) -> None:
        self._links = links
        self._accounts = accounts
        self._categories = categories
        self._users = users
        self._calendar = calendar
        self._clock = clock

    def list_links(
        self, user_id: int, account_id: int, *, include_closed: bool = False
    ) -> list[FundCategory]:
        """The categories the account covers (none for an account that is not a fund)."""
        account = self._account(user_id, account_id)
        categories = {c.id: c for c in self._categories.list_for_user(user_id)}
        return [
            FundCategory(link=link, category=categories[link.category_id])
            for link in self._links.list_for_account(account.id)
            if include_closed or link.is_open
        ]

    def replace_links(
        self,
        user_id: int,
        account_id: int,
        category_ids: Sequence[int],
        *,
        starts_on: date | None = None,
    ) -> list[FundCategory]:
        """Make ``category_ids`` the categories the fund covers. Links that leave are closed
        today; new ones start on ``starts_on`` (default: the start of the current budget
        period), never overlapping a closed link of another fund."""
        account = self._account(user_id, account_id)
        if account.type is not AccountType.FUND:
            raise DomainValidationError("Only fund accounts can cover categories")
        base = self._user(user_id).base_currency
        if account.currency != base:
            raise DomainValidationError(
                f"Only funds in the base currency ({base}) can cover categories"
            )
        categories = {c.id: c for c in self._categories.list_for_user(user_id)}
        requested = list(dict.fromkeys(category_ids))
        for category_id in requested:
            category = categories.get(category_id)
            if category is None:
                raise NotFoundError("Category not found")
            if category.kind is not CategoryKind.EXPENSE:
                raise DomainValidationError("Funds can only cover expense categories")
            if category.parent_id in requested:
                raise DomainValidationError("Link either a group or its categories, not both")

        today = self._calendar.today(user_id)
        default_start = starts_on or self._calendar.period_on(user_id, today).starts_on
        now = self._clock.now()
        every_link = self._links.list_for_user(user_id)
        own = [link for link in every_link if link.account_id == account.id]
        open_own = {link.category_id: link for link in own if link.is_open}
        others = [link for link in every_link if link.account_id != account.id]

        for category_id, link in open_own.items():
            if category_id in requested:
                continue
            if link.starts_on > today:
                self._links.delete(link.id)
            else:
                self._links.set_end(link.id, ends_on=today, now=now)

        for category_id in requested:
            if category_id in open_own:
                continue
            category = categories[category_id]
            if category.is_archived:
                raise DomainValidationError(f"Category {category.name!r} is archived")
            family = _family(category_id, categories)
            if any(link.is_open and link.category_id in family for link in others):
                raise ConflictError(f"{category.name!r} is already covered by another fund")
            reopenable = [
                link
                for link in own
                if link.category_id == category_id
                and link.ends_on is not None
                and link.ends_on >= default_start - timedelta(days=1)
            ]
            if reopenable:
                self._links.set_end(reopenable[-1].id, ends_on=None, now=now)
                continue
            start = default_start
            ended = [
                link.ends_on
                for link in others
                if link.ends_on is not None and link.category_id in family and link.ends_on >= start
            ]
            if ended:
                start = max(ended) + timedelta(days=1)
            self._links.add(
                user_id, account_id=account.id, category_id=category_id, starts_on=start, now=now
            )
        return self.list_links(user_id, account.id)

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


class FundCalculator:
    """The figures of a fund on a day: balance, available, payable and the share of each
    card. Independent of budgets, so the budget status can show a line's fund."""

    def __init__(
        self,
        *,
        links: FundLinkRepository,
        ledger: FundLedger,
        accounts: AccountReader,
        categories: CategoryLister,
        users: UserReader,
    ) -> None:
        self._links = links
        self._ledger = ledger
        self._accounts = accounts
        self._categories = categories
        self._users = users

    def status(
        self, user_id: int, account: Account, on: date, *, period: Period | None = None
    ) -> FundStatus:
        categories = {c.id: c for c in self._categories.list_for_user(user_id)}
        links = self._links.list_for_account(account.id)
        entries = self._ledger.fund_entries(account.id, on)
        balance = sum(entry.amount for entry in entries)
        if not links or account.currency != self._base(user_id):
            return FundStatus(
                account=account,
                balance=balance,
                has_links=bool(links),
                categories=(),
                available=None,
                payable=None,
                cards=(),
                period=None,
            )
        view = self._view(user_id, account, links, categories, on, entries)
        available = view.available_on(on)
        return FundStatus(
            account=account,
            balance=balance,
            has_links=True,
            categories=tuple(
                FundCategory(link=link, category=categories[link.category_id])
                for link in links
                if link.covers(on)
            ),
            available=available,
            payable=balance - available,
            cards=self._cards(user_id, view, on),
            period=_period_view(view, period, on) if period is not None else None,
        )

    def availability(self, user_id: int, on: date) -> dict[int, FundAvailability]:
        """The available money of the fund covering each category on ``on``, by the linked
        category (or group) id."""
        base = self._base(user_id)
        categories = {c.id: c for c in self._categories.list_for_user(user_id)}
        by_account: dict[int, list[FundLink]] = {}
        for link in self._links.list_for_user(user_id):
            by_account.setdefault(link.account_id, []).append(link)
        result: dict[int, FundAvailability] = {}
        for account_id, links in by_account.items():
            covering = [link for link in links if link.covers(on)]
            account = self._accounts.get(user_id, account_id)
            if not covering or account is None or account.currency != base:
                continue
            entries = self._ledger.fund_entries(account.id, on)
            view = self._view(user_id, account, links, categories, on, entries)
            share = FundAvailability(account=account, available=view.available_on(on))
            for link in covering:
                result[link.category_id] = share
        return result

    def line_funds(self, user_id: int, on: date) -> dict[int, LineFund]:
        """Budgets' ``LineFundReader`` port."""
        return {
            category_id: LineFund(
                account_id=share.account.id, name=share.account.name, available=share.available
            )
            for category_id, share in self.availability(user_id, on).items()
        }

    def _view(
        self,
        user_id: int,
        account: Account,
        links: Sequence[FundLink],
        categories: dict[int, Category],
        on: date,
        entries: Sequence[FundEntry],
    ) -> FundLedgerView:
        linked = self._ledger.linked_spending(
            user_id, _windows(links, categories), until=on, exclude_account_id=account.id
        )
        return FundLedgerView(entries, linked, min(link.starts_on for link in links))

    def _cards(self, user_id: int, view: FundLedgerView, on: date) -> tuple[CardShare, ...]:
        accounts = {a.id: a for a in self._accounts.list(user_id, include_archived=True)}
        shares = []
        for card_id in sorted(view.card_ids(on)):
            card = accounts.get(card_id)
            if card is None or card.type is not AccountType.CREDIT_CARD:
                continue
            paid = view.payments_to(card_id, on)
            statement_on = last_statement_on(on, card.statement_day) if card.statement_day else None
            shares.append(
                CardShare(
                    account=card,
                    statement_on=statement_on,
                    statement_payable=max(0, view.linked_with(card_id, statement_on or on) - paid),
                    payable=view.linked_with(card_id, on) - paid,
                )
            )
        return tuple(shares)

    def _base(self, user_id: int) -> str:
        user = self._users.get_by_id(user_id)
        if user is None:
            raise NotFoundError("User not found")
        return user.base_currency


def _period_view(view: FundLedgerView, period: Period, on: date) -> FundPeriodView:
    available_at_start = view.available_on(period.starts_on - timedelta(days=1))
    spending = view.spending_between(period.starts_on, on)
    available = view.available_on(on)
    return FundPeriodView(
        starts_on=period.starts_on,
        ends_on=period.ends_on,
        available_at_start=available_at_start,
        # Derived so the view always adds up, even in the period of the first link.
        contributions=available - available_at_start + spending,
        spending=spending,
        available=available,
    )


class FundReportService:
    def __init__(
        self, *, calculator: FundCalculator, accounts: AccountReader, calendar: PeriodCalendar
    ) -> None:
        self._calculator = calculator
        self._accounts = accounts
        self._calendar = calendar

    def report(self, user_id: int, on: date | None = None) -> FundsReport:
        """Every active fund as of ``on`` (default today), with the view of the budget period
        that contains ``on``."""
        on = on or self._calendar.today(user_id)
        period = self._calendar.period_on(user_id, on)
        funds = [
            self._calculator.status(user_id, account, on, period=period)
            for account in self._accounts.list(user_id, include_archived=False)
            if account.type is AccountType.FUND
        ]
        return FundsReport(on=on, period=period, funds=tuple(funds))


class FundCategoryReferences:
    """Categories' ``CategoryReferences`` port: fund links point at categories."""

    def __init__(
        self, *, links: FundLinkRepository, categories: CategoryLister, clock: Clock
    ) -> None:
        self._links = links
        self._categories = categories
        self._clock = clock

    def describe_use(self, category_id: int) -> str | None:
        return "a fund" if self._links.category_in_use(category_id) else None

    def reassign(self, user_id: int, source_id: int, target_id: int) -> None:
        links = self._links.list_for_user(user_id)
        if any(link.category_id == source_id for link in links):
            if any(link.category_id == target_id for link in links):
                raise ConflictError(
                    "Both categories are covered by funds; unlink one of them before merging"
                )
            self._links.move_category(source_id, target_id, now=self._clock.now())
        # A merge can bring a category under a group covered by another fund.
        categories = {c.id: c for c in self._categories.list_for_user(user_id)}
        open_links = [link for link in self._links.list_for_user(user_id) if link.is_open]
        for link in open_links:
            family = _family(link.category_id, categories)
            if any(
                other.account_id != link.account_id and other.category_id in family
                for other in open_links
            ):
                raise ConflictError(
                    "After the merge two funds would cover the same categories; unlink one first"
                )


class FundAccountReferences:
    """Accounts' ``AccountReferences`` port: fund links point at fund accounts."""

    def __init__(self, links: FundLinkRepository) -> None:
        self._links = links

    def describe_use(self, account_id: int) -> str | None:
        return "fund categories" if self._links.account_in_use(account_id) else None
