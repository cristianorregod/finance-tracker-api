"""Report read models and the aggregation port. Nothing here is stored: every figure is
computed from transaction entries."""

from dataclasses import dataclass
from datetime import date
from typing import Protocol

from app.accounts.domain import Account
from app.categories.domain import Category
from app.currencies.domain import Currency, Money
from app.transactions.domain import TransactionKind


@dataclass(frozen=True, slots=True)
class AccountBalance:
    account_id: int
    # Sum of the account's entries, in the account currency.
    balance: Money
    # Valued with the most recent rate; None while the currency has no rate yet.
    balance_base: Money | None
    # Credit cards with a limit only: limit + balance (the balance of a card is negative).
    available_credit: Money | None


@dataclass(frozen=True, slots=True)
class NetWorthLine:
    account: Account
    balance: Money
    balance_base: Money


@dataclass(frozen=True, slots=True)
class NetWorth:
    currency: Currency
    assets: Money
    # Negative: liabilities carry negative balances.
    liabilities: Money
    net_worth: Money
    accounts: tuple[NetWorthLine, ...]


@dataclass(frozen=True, slots=True)
class MonthlyCashFlow:
    month: str  # YYYY-MM
    income: Money
    # Expenses minus refunds.
    expenses: Money

    @property
    def net(self) -> Money:
        return self.income - self.expenses


@dataclass(frozen=True, slots=True)
class CashFlow:
    currency: Currency
    months: tuple[MonthlyCashFlow, ...]
    income: Money
    expenses: Money

    @property
    def net(self) -> Money:
        return self.income - self.expenses


@dataclass(frozen=True, slots=True)
class CategorySpending:
    category: Category
    # Expenses minus refunds; for a group, including its categories.
    amount: Money
    children: tuple["CategorySpending", ...] = ()


@dataclass(frozen=True, slots=True)
class SpendingReport:
    currency: Currency
    total: Money
    groups: tuple[CategorySpending, ...]


@dataclass(frozen=True, slots=True)
class DailySpending:
    day: date
    # Expenses minus refunds of the day, and the running total since the first day.
    amount: Money
    cumulative: Money


@dataclass(frozen=True, slots=True)
class DailySpendingReport:
    currency: Currency
    start: date
    end: date
    total: Money
    days: tuple[DailySpending, ...]


@dataclass(frozen=True, slots=True)
class CardEntry:
    account_id: int
    occurred_on: date
    kind: TransactionKind
    # Signed, in the card currency.
    amount: int


@dataclass(frozen=True, slots=True)
class CardStatement:
    """A card's estimated statement. The ledger uses purchase dates and the bank posting
    dates, so these figures are estimates."""

    account: Account
    # Current balance (negative is debt), in the card currency.
    balance: Money
    # Without a statement day only the current debt is known: the statement fields are None.
    statement_on: date | None
    statement_balance: Money | None
    # Transfers received after the statement (payments).
    payments_since: Money | None
    # max(0, −statement balance − payments), or the current debt without a statement day.
    amount_due: Money
    # The first payment day after the statement; None without a payment day.
    due_on: date | None
    # Spending (expenses minus refunds) after the statement.
    current_cycle: Money | None


@dataclass(frozen=True, slots=True)
class MonthlyTotals:
    month: str
    income_base: int
    expenses_base: int


class ReportRepository(Protocol):
    def account_balances(self, user_id: int) -> dict[int, int]:
        """Sum of entry amounts per account (minor units of each account's currency)."""
        ...

    def monthly_cash_flow(self, user_id: int, start: date, end: date) -> list[MonthlyTotals]:
        """Income and net expenses (expenses minus refunds) per month, in base minor units.
        Transfers and adjustments are excluded."""
        ...

    def spending_by_category(self, user_id: int, start: date, end: date) -> dict[int, int]:
        """Net expenses (expenses minus refunds) per category, in base minor units."""
        ...

    def daily_spending(self, user_id: int, start: date, end: date) -> dict[date, int]:
        """Net expenses (expenses minus refunds) per day with spending, in base minor units."""
        ...

    def card_entries(self, account_ids: list[int], until: date) -> list[CardEntry]:
        """Entries of the given accounts dated on or before ``until``."""
        ...
