"""HTTP adapter for net worth and reports."""

import datetime as dt
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.accounts.domain import AccountKind, AccountType
from app.accounts.infrastructure import SqlAlchemyAccountRepository
from app.categories.infrastructure import SqlAlchemyCategoryRepository
from app.core.clock import Clock
from app.core.db import SessionDep
from app.currencies.domain import Money
from app.currencies.infrastructure import SqlAlchemyExchangeRateRepository
from app.currencies.service import ExchangeRateService
from app.identity.api import ClockDep, ReportsReader
from app.identity.infrastructure import SqlAlchemyUserRepository
from app.reports.domain import (
    CardStatement,
    CashFlow,
    CategorySpending,
    DailySpendingReport,
    NetWorth,
    SpendingReport,
)
from app.reports.infrastructure import SqlAlchemyReportRepository
from app.reports.service import ReportService

router = APIRouter(prefix="/v1", tags=["reports"])

FromDate = Annotated[dt.date, Query(alias="from")]
ToDate = Annotated[dt.date, Query(alias="to")]


# --- Schemas -----------------------------------------------------------------------------


class NetWorthAccountResponse(BaseModel):
    account_id: int
    name: str
    type: AccountType
    kind: AccountKind
    is_archived: bool
    currency: str
    balance: str
    balance_base: str


class NetWorthResponse(BaseModel):
    currency: str
    assets: str
    # Negative: liabilities carry negative balances.
    liabilities: str
    net_worth: str
    accounts: list[NetWorthAccountResponse]

    @classmethod
    def from_domain(cls, report: NetWorth) -> "NetWorthResponse":
        return cls(
            currency=report.currency.code,
            assets=report.assets.to_decimal_string(),
            liabilities=report.liabilities.to_decimal_string(),
            net_worth=report.net_worth.to_decimal_string(),
            accounts=[
                NetWorthAccountResponse(
                    account_id=line.account.id,
                    name=line.account.name,
                    type=line.account.type,
                    kind=line.account.kind,
                    is_archived=line.account.is_archived,
                    currency=line.account.currency,
                    balance=line.balance.to_decimal_string(),
                    balance_base=line.balance_base.to_decimal_string(),
                )
                for line in report.accounts
            ],
        )


class MonthlyCashFlowResponse(BaseModel):
    month: str
    income: str
    # Expenses minus refunds.
    expenses: str
    net: str


class CashFlowResponse(BaseModel):
    currency: str
    months: list[MonthlyCashFlowResponse]
    income: str
    expenses: str
    net: str

    @classmethod
    def from_domain(cls, report: CashFlow) -> "CashFlowResponse":
        return cls(
            currency=report.currency.code,
            months=[
                MonthlyCashFlowResponse(
                    month=month.month,
                    income=month.income.to_decimal_string(),
                    expenses=month.expenses.to_decimal_string(),
                    net=month.net.to_decimal_string(),
                )
                for month in report.months
            ],
            income=report.income.to_decimal_string(),
            expenses=report.expenses.to_decimal_string(),
            net=report.net.to_decimal_string(),
        )


class CategorySpendingResponse(BaseModel):
    category_id: int
    name: str
    amount: str

    @classmethod
    def from_domain(cls, item: CategorySpending) -> "CategorySpendingResponse":
        return cls(
            category_id=item.category.id,
            name=item.category.name,
            amount=item.amount.to_decimal_string(),
        )


class GroupSpendingResponse(CategorySpendingResponse):
    # Includes spending recorded directly on the group.
    categories: list[CategorySpendingResponse]


class SpendingResponse(BaseModel):
    currency: str
    total: str
    groups: list[GroupSpendingResponse]

    @classmethod
    def from_domain(cls, report: SpendingReport) -> "SpendingResponse":
        return cls(
            currency=report.currency.code,
            total=report.total.to_decimal_string(),
            groups=[
                GroupSpendingResponse(
                    **CategorySpendingResponse.from_domain(group).model_dump(),
                    categories=[
                        CategorySpendingResponse.from_domain(child) for child in group.children
                    ],
                )
                for group in report.groups
            ],
        )


class DailySpendingDayResponse(BaseModel):
    date: dt.date
    # Expenses minus refunds of the day.
    amount: str
    # Running total from the first day of the range.
    cumulative: str


class DailySpendingResponse(BaseModel):
    currency: str
    start: dt.date = Field(serialization_alias="from")
    end: dt.date = Field(serialization_alias="to")
    total: str
    days: list[DailySpendingDayResponse]

    @classmethod
    def from_domain(cls, report: DailySpendingReport) -> "DailySpendingResponse":
        return cls(
            currency=report.currency.code,
            start=report.start,
            end=report.end,
            total=report.total.to_decimal_string(),
            days=[
                DailySpendingDayResponse(
                    date=day.day,
                    amount=day.amount.to_decimal_string(),
                    cumulative=day.cumulative.to_decimal_string(),
                )
                for day in report.days
            ],
        )


class CardStatementResponse(BaseModel):
    account_id: int
    name: str
    # Every amount is in the card currency.
    currency: str
    statement_day: int | None
    payment_due_day: int | None
    # Current balance (negative is debt).
    balance: str
    # Null without a statement day: then amount_due is the current debt.
    statement_on: dt.date | None
    statement_balance: str | None
    payments_since_statement: str | None
    amount_due: str
    due_on: dt.date | None
    # Spending after the statement (the cycle in progress).
    current_cycle: str | None
    # Always true: the ledger uses purchase dates and the bank uses posting dates.
    is_estimate: bool = True

    @classmethod
    def from_domain(cls, statement: CardStatement) -> "CardStatementResponse":
        def optional(money: Money | None) -> str | None:
            return money.to_decimal_string() if money is not None else None

        return cls(
            account_id=statement.account.id,
            name=statement.account.name,
            currency=statement.account.currency,
            statement_day=statement.account.statement_day,
            payment_due_day=statement.account.payment_due_day,
            balance=statement.balance.to_decimal_string(),
            statement_on=statement.statement_on,
            statement_balance=optional(statement.statement_balance),
            payments_since_statement=optional(statement.payments_since),
            amount_due=statement.amount_due.to_decimal_string(),
            due_on=statement.due_on,
            current_cycle=optional(statement.current_cycle),
        )


class CardStatementsResponse(BaseModel):
    # Today in the user's timezone: the statements are the last ones on or before it.
    on: dt.date
    cards: list[CardStatementResponse]


# --- Dependencies ------------------------------------------------------------------------


def build_report_service(session: Session, clock: Clock) -> ReportService:
    """Wire the service on a session (also used by the accounts adapter)."""
    return ReportService(
        reports=SqlAlchemyReportRepository(session),
        accounts=SqlAlchemyAccountRepository(session),
        categories=SqlAlchemyCategoryRepository(session),
        users=SqlAlchemyUserRepository(session),
        rates=ExchangeRateService(rates=SqlAlchemyExchangeRateRepository(session), clock=clock),
        clock=clock,
    )


def get_report_service(session: SessionDep, clock: ClockDep) -> ReportService:
    return build_report_service(session, clock)


ReportServiceDep = Annotated[ReportService, Depends(get_report_service)]


# --- Routes ------------------------------------------------------------------------------


@router.get("/net-worth", response_model=NetWorthResponse)
def read_net_worth(principal: ReportsReader, reports: ReportServiceDep) -> NetWorthResponse:
    return NetWorthResponse.from_domain(reports.net_worth(principal.user_id))


@router.get("/reports/cash-flow", response_model=CashFlowResponse)
def read_cash_flow(
    principal: ReportsReader, reports: ReportServiceDep, start: FromDate, end: ToDate
) -> CashFlowResponse:
    return CashFlowResponse.from_domain(reports.cash_flow(principal.user_id, start, end))


@router.get("/reports/spending-by-category", response_model=SpendingResponse)
def read_spending_by_category(
    principal: ReportsReader, reports: ReportServiceDep, start: FromDate, end: ToDate
) -> SpendingResponse:
    return SpendingResponse.from_domain(reports.spending_by_category(principal.user_id, start, end))


@router.get("/reports/daily-spending", response_model=DailySpendingResponse)
def read_daily_spending(
    principal: ReportsReader, reports: ReportServiceDep, start: FromDate, end: ToDate
) -> DailySpendingResponse:
    """Net spending per day and its running total; at most 92 days."""
    return DailySpendingResponse.from_domain(reports.daily_spending(principal.user_id, start, end))


@router.get("/reports/card-statements", response_model=CardStatementsResponse)
def read_card_statements(
    principal: ReportsReader, reports: ReportServiceDep
) -> CardStatementsResponse:
    """The estimated statement of every active credit card."""
    today, statements = reports.card_statements(principal.user_id)
    return CardStatementsResponse(
        on=today, cards=[CardStatementResponse.from_domain(item) for item in statements]
    )
