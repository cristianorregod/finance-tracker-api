"""HTTP adapter for budgets: settings and the lines of each period."""

import datetime as dt
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.budgets.domain import BudgetSettings, LineBehavior, PeriodBudget
from app.budgets.infrastructure import (
    SqlAlchemyBudgetPeriodRepository,
    SqlAlchemyBudgetSettingsRepository,
)
from app.budgets.service import BudgetService, LineInput
from app.categories.infrastructure import SqlAlchemyCategoryRepository
from app.core.api import ReferenceId, ResourceId
from app.core.clock import Clock
from app.core.db import SessionDep
from app.currencies.domain import Currency, Money
from app.identity.api import ClockDep, ReportsReader, SessionPrincipal
from app.identity.infrastructure import SqlAlchemyUserRepository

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
