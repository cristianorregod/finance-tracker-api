"""SQL aggregations behind the reports. Sums are computed by the database."""

from datetime import date

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.reports.domain import CardEntry, MonthlyTotals
from app.transactions.domain import TransactionKind
from app.transactions.infrastructure import TransactionEntryModel, TransactionModel

_INCOME = (TransactionKind.INCOME.value,)
_SPENDING = (TransactionKind.EXPENSE.value, TransactionKind.REFUND.value)

_Entry = TransactionEntryModel
_Transaction = TransactionModel


class SqlAlchemyReportRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def account_balances(self, user_id: int) -> dict[int, int]:
        query = (
            select(_Entry.account_id, func.sum(_Entry.amount))
            .join(_Transaction, _Entry.transaction_id == _Transaction.id)
            .where(_Transaction.user_id == user_id)
            .group_by(_Entry.account_id)
        )
        return {account_id: int(total) for account_id, total in self._session.execute(query)}

    def monthly_cash_flow(self, user_id: int, start: date, end: date) -> list[MonthlyTotals]:
        # Dates are stored as ISO text in SQLite/libSQL, so strftime yields the month.
        month = func.strftime("%Y-%m", _Transaction.occurred_on)
        income = func.sum(case((_Transaction.kind.in_(_INCOME), _Entry.amount_base), else_=0))
        # Expenses are negative and refunds positive: negating their sum gives net spending.
        expenses = func.sum(case((_Transaction.kind.in_(_SPENDING), -_Entry.amount_base), else_=0))
        query = (
            select(month, income, expenses)
            .join(_Transaction, _Entry.transaction_id == _Transaction.id)
            .where(
                _Transaction.user_id == user_id,
                _Transaction.kind.in_(_INCOME + _SPENDING),
                _Transaction.occurred_on >= start,
                _Transaction.occurred_on <= end,
            )
            .group_by(month)
            .order_by(month)
        )
        return [
            MonthlyTotals(month=row_month, income_base=int(row_income), expenses_base=int(row_exp))
            for row_month, row_income, row_exp in self._session.execute(query)
        ]

    def spending_by_category(self, user_id: int, start: date, end: date) -> dict[int, int]:
        query = (
            select(_Transaction.category_id, func.sum(-_Entry.amount_base))
            .join(_Transaction, _Entry.transaction_id == _Transaction.id)
            .where(
                _Transaction.user_id == user_id,
                _Transaction.kind.in_(_SPENDING),
                _Transaction.occurred_on >= start,
                _Transaction.occurred_on <= end,
            )
            .group_by(_Transaction.category_id)
        )
        return {
            category_id: int(total)
            for category_id, total in self._session.execute(query)
            if category_id is not None
        }

    def daily_spending(self, user_id: int, start: date, end: date) -> dict[date, int]:
        query = (
            select(_Transaction.occurred_on, func.sum(-_Entry.amount_base))
            .join(_Transaction, _Entry.transaction_id == _Transaction.id)
            .where(
                _Transaction.user_id == user_id,
                _Transaction.kind.in_(_SPENDING),
                _Transaction.occurred_on >= start,
                _Transaction.occurred_on <= end,
            )
            .group_by(_Transaction.occurred_on)
        )
        return {day: int(total) for day, total in self._session.execute(query)}

    def card_entries(self, account_ids: list[int], until: date) -> list[CardEntry]:
        if not account_ids:
            return []
        query = (
            select(_Entry.account_id, _Transaction.occurred_on, _Transaction.kind, _Entry.amount)
            .join(_Transaction, _Entry.transaction_id == _Transaction.id)
            .where(_Entry.account_id.in_(account_ids), _Transaction.occurred_on <= until)
            .order_by(_Transaction.occurred_on, _Entry.id)
        )
        return [
            CardEntry(
                account_id=account_id,
                occurred_on=occurred_on,
                kind=TransactionKind(kind),
                amount=amount,
            )
            for account_id, occurred_on, kind, amount in self._session.execute(query)
        ]
