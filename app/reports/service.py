"""Report use cases: balances, net worth, cash flow, spending and card statements."""

from collections.abc import Sequence
from datetime import date, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

from app.accounts.domain import (
    Account,
    AccountKind,
    AccountType,
    last_statement_on,
    payment_due_after,
)
from app.categories.domain import Category
from app.core.clock import Clock, local_today
from app.core.errors import DomainValidationError, NotFoundError
from app.currencies.domain import Currency, ExchangeRateMissingError, Money, get_currency
from app.currencies.service import ExchangeRateService
from app.identity.domain import User
from app.reports.domain import (
    AccountBalance,
    CardEntry,
    CardStatement,
    CashFlow,
    CategorySpending,
    DailySpending,
    DailySpendingReport,
    MonthlyCashFlow,
    NetWorth,
    NetWorthLine,
    ReportRepository,
    SpendingReport,
)
from app.transactions.domain import TransactionKind

# Longest range of the daily spending report (a quarter).
MAX_DAILY_SPENDING_DAYS = 92


class AccountLister(Protocol):
    def list(self, user_id: int, *, include_archived: bool) -> list[Account]: ...


class CategoryLister(Protocol):
    def list_for_user(self, user_id: int) -> list[Category]: ...


class UserReader(Protocol):
    def get_by_id(self, user_id: int) -> User | None: ...


def _months(start: date, end: date) -> list[str]:
    months = []
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        months.append(f"{year:04d}-{month:02d}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return months


def _validate_range(start: date, end: date) -> None:
    if start > end:
        raise DomainValidationError("'from' must be on or before 'to'")


class ReportService:
    def __init__(
        self,
        *,
        reports: ReportRepository,
        accounts: AccountLister,
        categories: CategoryLister,
        users: UserReader,
        rates: ExchangeRateService,
        clock: Clock,
    ) -> None:
        self._reports = reports
        self._accounts = accounts
        self._categories = categories
        self._users = users
        self._rates = rates
        self._clock = clock

    def base_currency(self, user_id: int) -> Currency:
        return get_currency(self._user(user_id).base_currency)

    def account_balances(
        self, user_id: int, accounts: Sequence[Account]
    ) -> dict[int, AccountBalance]:
        """Balances of the given accounts of the user. ``balance_base`` uses the most recent
        rate on or before today and is None while the currency has no rate."""
        user = self._user(user_id)
        totals = self._reports.account_balances(user_id)
        result = {}
        for account in accounts:
            balance = Money(totals.get(account.id, 0), get_currency(account.currency))
            try:
                balance_base: Money | None = self._value(user, balance)
            except ExchangeRateMissingError:
                balance_base = None
            available_credit = None
            if account.type is AccountType.CREDIT_CARD and account.credit_limit is not None:
                available_credit = Money(account.credit_limit, balance.currency) + balance
            result[account.id] = AccountBalance(
                account_id=account.id,
                balance=balance,
                balance_base=balance_base,
                available_credit=available_credit,
            )
        return result

    def net_worth(self, user_id: int) -> NetWorth:
        """Assets, liabilities and their sum in the base currency, valued with the most recent
        rates. Accounts excluded from net worth are skipped; archived ones still count."""
        user = self._user(user_id)
        base = get_currency(user.base_currency)
        totals = self._reports.account_balances(user_id)
        lines = []
        assets = liabilities = Money(0, base)
        for account in self._accounts.list(user_id, include_archived=True):
            if not account.include_in_net_worth:
                continue
            balance = Money(totals.get(account.id, 0), get_currency(account.currency))
            balance_base = self._value(user, balance)
            if account.kind is AccountKind.LIABILITY:
                liabilities += balance_base
            else:
                assets += balance_base
            lines.append(NetWorthLine(account=account, balance=balance, balance_base=balance_base))
        return NetWorth(
            currency=base,
            assets=assets,
            liabilities=liabilities,
            net_worth=assets + liabilities,
            accounts=tuple(lines),
        )

    def cash_flow(self, user_id: int, start: date, end: date) -> CashFlow:
        """Income, expenses (minus refunds) and net per month, in the base currency."""
        _validate_range(start, end)
        base = self.base_currency(user_id)
        by_month = {row.month: row for row in self._reports.monthly_cash_flow(user_id, start, end)}
        months = []
        for month in _months(start, end):
            row = by_month.get(month)
            months.append(
                MonthlyCashFlow(
                    month=month,
                    income=Money(row.income_base if row else 0, base),
                    expenses=Money(row.expenses_base if row else 0, base),
                )
            )
        return CashFlow(
            currency=base,
            months=tuple(months),
            income=Money(sum(month.income.amount for month in months), base),
            expenses=Money(sum(month.expenses.amount for month in months), base),
        )

    def spending_by_category(self, user_id: int, start: date, end: date) -> SpendingReport:
        """Net spending per group and category, largest first; categories without spending in
        the range are left out."""
        _validate_range(start, end)
        base = self.base_currency(user_id)
        spent = self._reports.spending_by_category(user_id, start, end)
        categories = self._categories.list_for_user(user_id)
        groups = []
        for group in (category for category in categories if category.is_group):
            children = [
                CategorySpending(category=child, amount=Money(spent[child.id], base))
                for child in categories
                if child.parent_id == group.id and spent.get(child.id, 0) != 0
            ]
            total = spent.get(group.id, 0) + sum(child.amount.amount for child in children)
            if total == 0 and not children:
                continue
            children.sort(key=lambda item: -item.amount.amount)
            groups.append(
                CategorySpending(
                    category=group, amount=Money(total, base), children=tuple(children)
                )
            )
        groups.sort(key=lambda item: -item.amount.amount)
        return SpendingReport(
            currency=base,
            total=Money(sum(group.amount.amount for group in groups), base),
            groups=tuple(groups),
        )

    def daily_spending(self, user_id: int, start: date, end: date) -> DailySpendingReport:
        """Net spending per day (every day of the range, zero included) and its running total,
        for at most ``MAX_DAILY_SPENDING_DAYS`` days."""
        _validate_range(start, end)
        length = (end - start).days + 1
        if length > MAX_DAILY_SPENDING_DAYS:
            raise DomainValidationError(
                f"The range can span at most {MAX_DAILY_SPENDING_DAYS} days"
            )
        base = self.base_currency(user_id)
        spent = self._reports.daily_spending(user_id, start, end)
        days = []
        cumulative = 0
        for offset in range(length):
            day = start + timedelta(days=offset)
            cumulative += spent.get(day, 0)
            days.append(
                DailySpending(
                    day=day,
                    amount=Money(spent.get(day, 0), base),
                    cumulative=Money(cumulative, base),
                )
            )
        return DailySpendingReport(
            currency=base, start=start, end=end, total=Money(cumulative, base), days=tuple(days)
        )

    def card_statements(self, user_id: int) -> tuple[date, list[CardStatement]]:
        """Today and the estimated statement of every active credit card: the last statement
        (cut-off) on or before today, what is due after the payments received since, the due
        date and the spending of the cycle in progress."""
        today = local_today(self._clock, self._user(user_id).timezone)
        cards = [
            account
            for account in self._accounts.list(user_id, include_archived=False)
            if account.type is AccountType.CREDIT_CARD
        ]
        entries: dict[int, list[CardEntry]] = {card.id: [] for card in cards}
        for entry in self._reports.card_entries(list(entries), today):
            entries[entry.account_id].append(entry)
        return today, [_card_statement(card, entries[card.id], today) for card in cards]

    def _value(self, user: User, money: Money) -> Money:
        """Value in the base currency with the most recent rate on or before today."""
        today = self._clock.now().astimezone(ZoneInfo(user.timezone)).date()
        return self._rates.convert(money, get_currency(user.base_currency), today)

    def _user(self, user_id: int) -> User:
        user = self._users.get_by_id(user_id)
        if user is None:
            raise NotFoundError("User not found")
        return user


_SPENDING_KINDS = (TransactionKind.EXPENSE, TransactionKind.REFUND)


def _card_statement(card: Account, entries: Sequence[CardEntry], today: date) -> CardStatement:
    currency = get_currency(card.currency)
    balance = sum(entry.amount for entry in entries)
    if card.statement_day is None:
        return CardStatement(
            account=card,
            balance=Money(balance, currency),
            statement_on=None,
            statement_balance=None,
            payments_since=None,
            amount_due=Money(max(0, -balance), currency),
            due_on=None,
            current_cycle=None,
        )
    statement_on = last_statement_on(today, card.statement_day)
    statement_balance = sum(entry.amount for entry in entries if entry.occurred_on <= statement_on)
    after = [entry for entry in entries if entry.occurred_on > statement_on]
    payments = sum(
        entry.amount
        for entry in after
        if entry.kind is TransactionKind.TRANSFER and entry.amount > 0
    )
    cycle = sum(-entry.amount for entry in after if entry.kind in _SPENDING_KINDS)
    return CardStatement(
        account=card,
        balance=Money(balance, currency),
        statement_on=statement_on,
        statement_balance=Money(statement_balance, currency),
        payments_since=Money(payments, currency),
        amount_due=Money(max(0, -statement_balance - payments), currency),
        due_on=(
            payment_due_after(statement_on, card.payment_due_day)
            if card.payment_due_day is not None
            else None
        ),
        current_cycle=Money(cycle, currency),
    )
