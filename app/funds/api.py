"""HTTP adapter for funds: the categories a fund covers and the funds report."""

import datetime as dt
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.accounts.infrastructure import SqlAlchemyAccountRepository
from app.budgets.api import build_budget_service
from app.categories.infrastructure import SqlAlchemyCategoryRepository
from app.core.api import ReferenceId, ResourceId
from app.core.clock import Clock
from app.core.db import SessionDep
from app.currencies.domain import Money, get_currency
from app.funds.infrastructure import SqlAlchemyFundLedger, SqlAlchemyFundLinkRepository
from app.funds.service import (
    FundCalculator,
    FundCategory,
    FundLinkService,
    FundReportService,
    FundsReport,
    FundStatus,
)
from app.identity.api import AccountsReader, ClockDep, ReportsReader, SessionPrincipal
from app.identity.infrastructure import SqlAlchemyUserRepository

router = APIRouter(prefix="/v1", tags=["funds"])

_MAX_CATEGORIES = 100


# --- Schemas -----------------------------------------------------------------------------


class FundCategoryResponse(BaseModel):
    category_id: int
    name: str
    parent_id: int | None
    # Spending of the category comes out of the fund from this day on.
    starts_on: dt.date
    # Set when the link was closed (unlinked); the link no longer counts after this day.
    ends_on: dt.date | None

    @classmethod
    def from_domain(cls, item: FundCategory) -> "FundCategoryResponse":
        return cls(
            category_id=item.category.id,
            name=item.category.name,
            parent_id=item.category.parent_id,
            starts_on=item.link.starts_on,
            ends_on=item.link.ends_on,
        )


class ReplaceFundCategoriesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Expense categories or groups; links missing from the list are closed today.
    category_ids: list[ReferenceId] = Field(max_length=_MAX_CATEGORIES)
    # Start of the new links; defaults to the start of the current budget period.
    starts_on: dt.date | None = None


class FundCardResponse(BaseModel):
    account_id: int
    name: str
    # Last statement (cut-off) on or before the report date; null without a statement day.
    statement_on: dt.date | None
    # What to transfer from the fund when paying that statement.
    statement_payable: str
    # Linked spending with this card minus the fund's payments to it.
    payable: str


class FundPeriodResponse(BaseModel):
    available_at_start: str
    contributions: str
    spending: str
    available: str


class FundReportItemResponse(BaseModel):
    account_id: int
    name: str
    currency: str
    # As of the report date, in the account currency.
    balance: str
    # Without links a fund only shows its balance: the fields below are null or empty.
    has_links: bool
    categories: list[FundCategoryResponse]
    available: str | None
    # Balance − available: what the fund still owes the accounts that paid its spending.
    payable: str | None
    # The fund paid cards more than it owed them.
    overpaid: bool
    cards: list[FundCardResponse]
    # The budget period of the report (`period` at the top level).
    this_period: FundPeriodResponse | None

    @classmethod
    def from_domain(cls, status: FundStatus) -> "FundReportItemResponse":
        currency = get_currency(status.account.currency)

        def money(amount: int) -> str:
            return Money(amount, currency).to_decimal_string()

        period = status.period
        return cls(
            account_id=status.account.id,
            name=status.account.name,
            currency=currency.code,
            balance=money(status.balance),
            has_links=status.has_links,
            categories=[FundCategoryResponse.from_domain(item) for item in status.categories],
            available=money(status.available) if status.available is not None else None,
            payable=money(status.payable) if status.payable is not None else None,
            overpaid=status.overpaid,
            cards=[
                FundCardResponse(
                    account_id=card.account.id,
                    name=card.account.name,
                    statement_on=card.statement_on,
                    statement_payable=money(card.statement_payable),
                    payable=money(card.payable),
                )
                for card in status.cards
            ],
            this_period=(
                FundPeriodResponse(
                    available_at_start=money(period.available_at_start),
                    contributions=money(period.contributions),
                    spending=money(period.spending),
                    available=money(period.available),
                )
                if period is not None
                else None
            ),
        )


class ReportPeriodResponse(BaseModel):
    starts_on: dt.date
    ends_on: dt.date


class FundsReportResponse(BaseModel):
    on: dt.date
    # The budget period containing `on`.
    period: ReportPeriodResponse
    funds: list[FundReportItemResponse]

    @classmethod
    def from_domain(cls, report: FundsReport) -> "FundsReportResponse":
        return cls(
            on=report.on,
            period=ReportPeriodResponse(
                starts_on=report.period.starts_on, ends_on=report.period.ends_on
            ),
            funds=[FundReportItemResponse.from_domain(status) for status in report.funds],
        )


# --- Dependencies ------------------------------------------------------------------------


def build_fund_calculator(session: Session) -> FundCalculator:
    return FundCalculator(
        links=SqlAlchemyFundLinkRepository(session),
        ledger=SqlAlchemyFundLedger(session),
        accounts=SqlAlchemyAccountRepository(session),
        categories=SqlAlchemyCategoryRepository(session),
        users=SqlAlchemyUserRepository(session),
    )


def get_fund_link_service(session: SessionDep, clock: ClockDep) -> FundLinkService:
    return FundLinkService(
        links=SqlAlchemyFundLinkRepository(session),
        accounts=SqlAlchemyAccountRepository(session),
        categories=SqlAlchemyCategoryRepository(session),
        users=SqlAlchemyUserRepository(session),
        calendar=build_budget_service(session, clock),
        clock=clock,
    )


def build_fund_report_service(session: Session, clock: Clock) -> FundReportService:
    return FundReportService(
        calculator=build_fund_calculator(session),
        accounts=SqlAlchemyAccountRepository(session),
        calendar=build_budget_service(session, clock),
    )


def get_fund_report_service(session: SessionDep, clock: ClockDep) -> FundReportService:
    return build_fund_report_service(session, clock)


FundLinkServiceDep = Annotated[FundLinkService, Depends(get_fund_link_service)]
FundReportServiceDep = Annotated[FundReportService, Depends(get_fund_report_service)]


# --- Routes ------------------------------------------------------------------------------


@router.get("/accounts/{account_id}/fund-categories", response_model=list[FundCategoryResponse])
def list_fund_categories(
    account_id: ResourceId,
    principal: AccountsReader,
    links: FundLinkServiceDep,
    include_closed: bool = False,
) -> list[FundCategoryResponse]:
    found = links.list_links(principal.user_id, account_id, include_closed=include_closed)
    return [FundCategoryResponse.from_domain(item) for item in found]


@router.put("/accounts/{account_id}/fund-categories", response_model=list[FundCategoryResponse])
def replace_fund_categories(
    account_id: ResourceId,
    payload: ReplaceFundCategoriesRequest,
    principal: SessionPrincipal,
    links: FundLinkServiceDep,
) -> list[FundCategoryResponse]:
    """Set the categories the fund covers; returns its open links."""
    found = links.replace_links(
        principal.user_id, account_id, payload.category_ids, starts_on=payload.starts_on
    )
    return [FundCategoryResponse.from_domain(item) for item in found]


@router.get("/reports/funds", response_model=FundsReportResponse)
def read_funds_report(
    principal: ReportsReader,
    funds: FundReportServiceDep,
    on: Annotated[dt.date | None, Query(description="Defaults to today")] = None,
) -> FundsReportResponse:
    """Balance, available money, payable (total and per card statement) and the budget period
    view of every fund, as of ``on``."""
    return FundsReportResponse.from_domain(funds.report(principal.user_id, on))
