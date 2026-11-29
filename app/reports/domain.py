"""Report read models and the aggregation port. Nothing here is stored: every figure is
computed from transaction entries."""

from dataclasses import dataclass
from datetime import date
from typing import Protocol

from app.accounts.domain import Account
from app.categories.domain import Category
from app.currencies.domain import Currency, Money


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
