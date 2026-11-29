"""HTTP adapter for budgets: settings and the lines of each period."""

import datetime as dt
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.accounts.infrastructure import SqlAlchemyAccountRepository
from app.budgets.domain import (
    BudgetSettings,
    BudgetStatus,
    LineBehavior,
    LineStatus,
    PaceStatus,
    PeriodBudget,
)
from app.budgets.infrastructure import (
    SqlAlchemyBudgetPeriodRepository,
    SqlAlchemyBudgetSettingsRepository,
)
from app.budgets.service import BudgetService, BudgetStatusService, LineInput
from app.categories.infrastructure import SqlAlchemyCategoryRepository
from app.core.api import ReferenceId, ResourceId
from app.core.clock import Clock
from app.core.db import SessionDep
from app.currencies.domain import Currency, Money
from app.funds.infrastructure import SqlAlchemyFundLedger, SqlAlchemyFundLinkRepository
from app.funds.service import FundCalculator
from app.identity.api import ClockDep, ReportsReader, SessionPrincipal
from app.identity.infrastructure import SqlAlchemyUserRepository
from app.reports.infrastructure import SqlAlchemyReportRepository

router = APIRouter(prefix="/v1", tags=["budgets"])

_AMOUNT_LIMIT = 40
_MAX_LINES = 200

DecimalAmount = Annotated[str, Field(min_length=1, max_length=_AMOUNT_LIMIT)]
# The first day of a budget period, e.g. 2026-11-01.
PeriodStart = Annotated[dt.date, Path(description="First day of the budget period")]


# --- Schemas -----------------------------------------------------------------------------


class BudgetSettingsResponse(BaseModel):
    # Day of the month each period starts on (1 = calendar month).
    start_day: int
    # Days over which the pace counts fixed expenses in full.
    fixed_ramp_days: int

    @classmethod
    def from_domain(cls, settings: BudgetSettings) -> "BudgetSettingsResponse":
        return cls(start_day=settings.start_day, fixed_ramp_days=settings.fixed_ramp_days)


class UpdateBudgetSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start_day: int = Field(ge=1, le=28)
    fixed_ramp_days: int = Field(ge=1, le=15)


class BudgetLineRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # An expense category or group.
    category_id: ReferenceId
    # Planned amount: a positive decimal string in the base currency.
    amount: DecimalAmount
    behavior: LineBehavior = LineBehavior.VARIABLE
    rollover: bool = False


class ReplaceBudgetLinesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lines: list[BudgetLineRequest] = Field(max_length=_MAX_LINES)


class PutBudgetLineRequest(BaseModel):
    """Create or change one line. Omitted fields keep the line's current values (a new line is
    variable and without rollover)."""

    model_config = ConfigDict(extra="forbid")

    amount: DecimalAmount
    behavior: LineBehavior | None = None
    rollover: bool | None = None


class BudgetLineResponse(BaseModel):
    category_id: int
    amount: str
    behavior: LineBehavior
    rollover: bool


class BudgetResponse(BaseModel):
    starts_on: dt.date
    ends_on: dt.date
    is_saved: bool
    # Start of the saved period the lines come from, while this one has none of its own.
    inherited_from: dt.date | None
    lines: list[BudgetLineResponse]

    @classmethod
    def from_domain(cls, budget: PeriodBudget, base: Currency) -> "BudgetResponse":
        return cls(
            starts_on=budget.period.starts_on,
            ends_on=budget.period.ends_on,
            is_saved=budget.period.is_saved,
            inherited_from=budget.inherited_from.starts_on if budget.inherited_from else None,
            lines=[
                BudgetLineResponse(
                    category_id=line.category_id,
                    amount=Money(line.amount, base).to_decimal_string(),
                    behavior=line.behavior,
                    rollover=line.rollover,
                )
                for line in budget.lines
            ],
        )


class BudgetPeriodStatusResponse(BaseModel):
    starts_on: dt.date
    ends_on: dt.date
    # Length of the period and today's position in it (1 = starts_on).
    days: int
    day: int
    is_saved: bool
    # Start of the saved period the lines come from ("Heredado de noviembre").
    inherited_from: dt.date | None


class BudgetTotalsResponse(BaseModel):
    # Sum of the line limits (amounts plus rollover), split by behavior.
    budget: str
    fixed: str
    variable: str
    # Everything spent in the period, budgeted or not (expenses minus refunds).
    spent: str
    unbudgeted: str
    # Budget minus spent; negative when over.
    remaining: str
    planned_today: str
    # Spent minus planned today: positive is over the pace.
    pace_diff: str
    pace_status: PaceStatus


class LineFundResponse(BaseModel):
    account_id: int
    name: str
    available: str


class BudgetLineStatusResponse(BaseModel):
    category_id: int
    name: str
    # The group of a category line; null for a group line.
    parent_id: int | None
    is_group: bool
    behavior: LineBehavior
    rollover: bool
    # Planned amount, rollover carried from the previous period, and their sum.
    amount: str
    carry: str
    limit: str
    spent: str
    remaining: str
    # Present only when spent exceeds the limit.
    over_by: str | None
    over_percent: int | None
    # Variable lines only: where spending should be today.
    pace_today: str | None
    # The fund covering the category, with its available money.
    fund: LineFundResponse | None


class UnbudgetedCategoryResponse(BaseModel):
    category_id: int
    name: str
    parent_id: int | None
    spent: str
    # Rounded up to the next 50,000: the amount offered by "Crear presupuesto".
    suggested_amount: str


class UnbudgetedResponse(BaseModel):
    # Spending of categories without a line. It can differ from the sum of `categories` when a
    # category has more refunds than expenses (only positive spending is listed).
    total: str
    categories: list[UnbudgetedCategoryResponse]


class BudgetHalfResponse(BaseModel):
    starts_on: dt.date
    ends_on: dt.date
    planned: str
    spent: str


class PlannedDayResponse(BaseModel):
    date: dt.date
    # Planned spending from the first day of the period through this day.
    planned: str


class BudgetStatusResponse(BaseModel):
    currency: str
    # The day the status is computed for.
    on: dt.date
    has_budget: bool
    period: BudgetPeriodStatusResponse
    totals: BudgetTotalsResponse
    lines: list[BudgetLineStatusResponse]
    unbudgeted: UnbudgetedResponse
    # Days 1-15 and 16-D of the period.
    halves: list[BudgetHalfResponse]
    planned_by_day: list[PlannedDayResponse]

    @classmethod
    def from_domain(cls, report: BudgetStatus, base: Currency) -> "BudgetStatusResponse":
        def money(amount: int) -> str:
            return Money(amount, base).to_decimal_string()

        def optional(amount: int | None) -> str | None:
            return money(amount) if amount is not None else None

        def line(item: LineStatus) -> BudgetLineStatusResponse:
            category = item.category
            return BudgetLineStatusResponse(
                category_id=category.id,
                name=category.name,
                parent_id=category.parent_id,
                is_group=category.is_group,
                behavior=item.line.behavior,
                rollover=item.line.rollover,
                amount=money(item.line.amount),
                carry=money(item.carry),
                limit=money(item.limit),
                spent=money(item.spent),
                remaining=money(item.remaining),
                over_by=optional(item.over_by),
                over_percent=item.over_percent,
                pace_today=optional(item.pace_today),
                fund=(
                    LineFundResponse(
                        account_id=item.fund.account_id,
                        name=item.fund.name,
                        available=money(item.fund.available),
                    )
                    if item.fund is not None
                    else None
                ),
            )

        period = report.budget.period
        inherited = report.budget.inherited_from
        return cls(
            currency=base.code,
            on=report.on,
            has_budget=bool(report.lines),
            period=BudgetPeriodStatusResponse(
                starts_on=period.starts_on,
                ends_on=period.ends_on,
                days=period.days,
                day=report.day,
                is_saved=period.is_saved,
                inherited_from=inherited.starts_on if inherited else None,
            ),
            totals=BudgetTotalsResponse(
                budget=money(report.total),
                fixed=money(report.fixed),
                variable=money(report.variable),
                spent=money(report.spent),
                unbudgeted=money(report.unbudgeted_spent),
                remaining=money(report.total - report.spent),
                planned_today=money(report.planned_today),
                pace_diff=money(report.pace_diff),
                pace_status=report.pace_status,
            ),
            lines=[line(item) for item in report.lines],
            unbudgeted=UnbudgetedResponse(
                total=money(report.unbudgeted_spent),
                categories=[
                    UnbudgetedCategoryResponse(
                        category_id=item.category.id,
                        name=item.category.name,
                        parent_id=item.category.parent_id,
                        spent=money(item.spent),
                        suggested_amount=money(item.suggested_amount),
                    )
                    for item in report.unbudgeted
                ],
            ),
            halves=[
                BudgetHalfResponse(
                    starts_on=half.starts_on,
                    ends_on=half.ends_on,
                    planned=money(half.planned),
                    spent=money(half.spent),
                )
                for half in report.halves
            ],
            planned_by_day=[
                PlannedDayResponse(
                    date=period.starts_on + dt.timedelta(days=index), planned=money(planned)
                )
                for index, planned in enumerate(report.planned_by_day)
            ],
        )


# --- Dependencies ------------------------------------------------------------------------


def build_budget_service(session: Session, clock: Clock) -> BudgetService:
    """Wire the service on a session (also used by other adapters)."""
    return BudgetService(
        settings=SqlAlchemyBudgetSettingsRepository(session),
        periods=SqlAlchemyBudgetPeriodRepository(session),
        categories=SqlAlchemyCategoryRepository(session),
        users=SqlAlchemyUserRepository(session),
        clock=clock,
    )


def get_budget_service(session: SessionDep, clock: ClockDep) -> BudgetService:
    return build_budget_service(session, clock)


BudgetServiceDep = Annotated[BudgetService, Depends(get_budget_service)]


def get_budget_status_service(session: SessionDep, clock: ClockDep) -> BudgetStatusService:
    categories = SqlAlchemyCategoryRepository(session)
    return BudgetStatusService(
        budgets=build_budget_service(session, clock),
        spending=SqlAlchemyReportRepository(session),
        categories=categories,
        funds=FundCalculator(
            links=SqlAlchemyFundLinkRepository(session),
            ledger=SqlAlchemyFundLedger(session),
            accounts=SqlAlchemyAccountRepository(session),
            categories=categories,
            users=SqlAlchemyUserRepository(session),
        ),
    )


BudgetStatusServiceDep = Annotated[BudgetStatusService, Depends(get_budget_status_service)]


def _present(budgets: BudgetService, user_id: int, budget: PeriodBudget) -> BudgetResponse:
    return BudgetResponse.from_domain(budget, budgets.base_currency(user_id))


# --- Routes ------------------------------------------------------------------------------


@router.get("/budget-settings", response_model=BudgetSettingsResponse)
def read_budget_settings(
    principal: ReportsReader, budgets: BudgetServiceDep
) -> BudgetSettingsResponse:
    return BudgetSettingsResponse.from_domain(budgets.get_settings(principal.user_id))


@router.put("/budget-settings", response_model=BudgetSettingsResponse)
def update_budget_settings(
    payload: UpdateBudgetSettingsRequest, principal: SessionPrincipal, budgets: BudgetServiceDep
) -> BudgetSettingsResponse:
    settings = budgets.update_settings(
        principal.user_id,
        BudgetSettings(start_day=payload.start_day, fixed_ramp_days=payload.fixed_ramp_days),
    )
    return BudgetSettingsResponse.from_domain(settings)


@router.put("/budgets/{starts_on}/lines", response_model=BudgetResponse)
def replace_budget_lines(
    starts_on: PeriodStart,
    payload: ReplaceBudgetLinesRequest,
    principal: SessionPrincipal,
    budgets: BudgetServiceDep,
) -> BudgetResponse:
    budget = budgets.replace_lines(
        principal.user_id,
        starts_on,
        [LineInput(**line.model_dump()) for line in payload.lines],
    )
    return _present(budgets, principal.user_id, budget)


@router.put("/budgets/{starts_on}/lines/{category_id}", response_model=BudgetResponse)
def put_budget_line(
    starts_on: PeriodStart,
    category_id: ResourceId,
    payload: PutBudgetLineRequest,
    principal: SessionPrincipal,
    budgets: BudgetServiceDep,
) -> BudgetResponse:
    budget = budgets.put_line(
        principal.user_id,
        starts_on,
        category_id,
        amount=payload.amount,
        behavior=payload.behavior,
        rollover=payload.rollover,
    )
    return _present(budgets, principal.user_id, budget)


@router.delete("/budgets/{starts_on}/lines/{category_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_budget_line(
    starts_on: PeriodStart,
    category_id: ResourceId,
    principal: SessionPrincipal,
    budgets: BudgetServiceDep,
) -> Response:
    budgets.delete_line(principal.user_id, starts_on, category_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/reports/budget-status", response_model=BudgetStatusResponse)
def read_budget_status(
    principal: ReportsReader,
    statuses: BudgetStatusServiceDep,
    budgets: BudgetServiceDep,
    on: Annotated[dt.date | None, Query(description="Defaults to today")] = None,
) -> BudgetStatusResponse:
    """The budget of the period containing ``on`` against its spending. Never writes: an
    inherited period stays unsaved."""
    report = statuses.status(principal.user_id, on)
    return BudgetStatusResponse.from_domain(report, budgets.base_currency(principal.user_id))
