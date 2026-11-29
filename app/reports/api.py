"""HTTP adapter for net worth and reports."""

import datetime as dt
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.accounts.domain import AccountKind, AccountType
from app.accounts.infrastructure import SqlAlchemyAccountRepository
from app.categories.infrastructure import SqlAlchemyCategoryRepository
from app.core.clock import Clock
from app.core.db import SessionDep
from app.currencies.infrastructure import SqlAlchemyExchangeRateRepository
from app.currencies.service import ExchangeRateService
from app.identity.api import ClockDep, CurrentPrincipal
from app.identity.infrastructure import SqlAlchemyUserRepository
from app.reports.domain import CashFlow, CategorySpending, NetWorth, SpendingReport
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
def read_net_worth(principal: CurrentPrincipal, reports: ReportServiceDep) -> NetWorthResponse:
    return NetWorthResponse.from_domain(reports.net_worth(principal.user_id))


@router.get("/reports/cash-flow", response_model=CashFlowResponse)
def read_cash_flow(
    principal: CurrentPrincipal, reports: ReportServiceDep, start: FromDate, end: ToDate
) -> CashFlowResponse:
    return CashFlowResponse.from_domain(reports.cash_flow(principal.user_id, start, end))


@router.get("/reports/spending-by-category", response_model=SpendingResponse)
def read_spending_by_category(
    principal: CurrentPrincipal, reports: ReportServiceDep, start: FromDate, end: ToDate
) -> SpendingResponse:
    return SpendingResponse.from_domain(reports.spending_by_category(principal.user_id, start, end))
