"""HTTP adapter for goals."""

import datetime as dt
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.accounts.infrastructure import SqlAlchemyAccountRepository
from app.budgets.api import build_budget_service
from app.core.api import ReferenceId, ResourceId
from app.core.db import SessionDep
from app.currencies.domain import Money
from app.goals.domain import GoalState
from app.goals.infrastructure import SqlAlchemyGoalRepository, SqlAlchemyTransferReader
from app.goals.service import GoalInput, GoalList, GoalProgress, GoalService
from app.identity.api import ClockDep, ReportsReader, SessionPrincipal
from app.reports.api import build_report_service

router = APIRouter(prefix="/v1/goals", tags=["goals"])

_TEXT_LIMIT = 200
_AMOUNT_LIMIT = 40

DecimalAmount = Annotated[str, Field(min_length=1, max_length=_AMOUNT_LIMIT)]


# --- Schemas -----------------------------------------------------------------------------


class GoalResponse(BaseModel):
    id: int
    name: str
    account_id: int
    account_name: str
    # Currency of the account: every amount of the goal is in it.
    currency: str
    target_amount: str
    target_date: dt.date | None
    is_archived: bool
    # The account balance.
    saved: str
    progress_percent: int
    remaining: str
    # Null without a target date.
    months_left: int | None
    suggested_monthly: str | None
    # Net transfers into the account in the current budget period.
    contributed_this_period: str
    status: GoalState

    @classmethod
    def from_domain(cls, item: GoalProgress) -> "GoalResponse":
        def money(amount: int) -> str:
            return Money(amount, item.currency).to_decimal_string()

        return cls(
            id=item.goal.id,
            name=item.goal.name,
            account_id=item.account.id,
            account_name=item.account.name,
            currency=item.currency.code,
            target_amount=money(item.goal.target_amount),
            target_date=item.goal.target_date,
            is_archived=item.goal.is_archived,
            saved=money(item.saved),
            progress_percent=item.progress_percent,
            remaining=money(item.remaining),
            months_left=item.months_left,
            suggested_monthly=(
                money(item.suggested_monthly) if item.suggested_monthly is not None else None
            ),
            contributed_this_period=money(item.contributed),
            status=item.state,
        )


class GoalPeriodResponse(BaseModel):
    starts_on: dt.date
    ends_on: dt.date


class GoalListResponse(BaseModel):
    # Base currency of `total_saved`.
    currency: str
    # Active goals' savings valued like net worth; null while a currency has no rate.
    total_saved: str | None
    # The budget period of `contributed_this_period`.
    period: GoalPeriodResponse
    goals: list[GoalResponse]

    @classmethod
    def from_domain(cls, report: GoalList) -> "GoalListResponse":
        return cls(
            currency=report.currency.code,
            total_saved=(
                report.total_saved.to_decimal_string() if report.total_saved is not None else None
            ),
            period=GoalPeriodResponse(
                starts_on=report.period.starts_on, ends_on=report.period.ends_on
            ),
            goals=[GoalResponse.from_domain(item) for item in report.goals],
        )


class CreateGoalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=_TEXT_LIMIT)
    # An asset account that holds the savings; at most one active goal per account.
    account_id: ReferenceId
    # Positive decimal string in the account currency.
    target_amount: DecimalAmount
    target_date: dt.date | None = None


class UpdateGoalRequest(BaseModel):
    """Partial update: only the fields present in the body change."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, max_length=_TEXT_LIMIT)
    account_id: ReferenceId | None = None
    target_amount: DecimalAmount | None = None
    # null removes the target date (and the suggestion).
    target_date: dt.date | None = None

    @model_validator(mode="after")
    def _reject_null_for_required_fields(self) -> "UpdateGoalRequest":
        for field in ("name", "account_id", "target_amount"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self

    def changes(self) -> dict[str, Any]:
        return self.model_dump(exclude_unset=True)


# --- Dependencies ------------------------------------------------------------------------


def get_goal_service(session: SessionDep, clock: ClockDep) -> GoalService:
    return GoalService(
        goals=SqlAlchemyGoalRepository(session),
        accounts=SqlAlchemyAccountRepository(session),
        balances=build_report_service(session, clock),
        transfers=SqlAlchemyTransferReader(session),
        calendar=build_budget_service(session, clock),
        clock=clock,
    )


GoalServiceDep = Annotated[GoalService, Depends(get_goal_service)]


# --- Routes ------------------------------------------------------------------------------


@router.get("", response_model=GoalListResponse)
def list_goals(
    principal: ReportsReader, goals: GoalServiceDep, include_archived: bool = False
) -> GoalListResponse:
    return GoalListResponse.from_domain(
        goals.list_goals(principal.user_id, include_archived=include_archived)
    )


@router.post("", response_model=GoalResponse, status_code=status.HTTP_201_CREATED)
def create_goal(
    payload: CreateGoalRequest, principal: SessionPrincipal, goals: GoalServiceDep
) -> GoalResponse:
    return GoalResponse.from_domain(
        goals.create_goal(principal.user_id, GoalInput(**payload.model_dump()))
    )


@router.patch("/{goal_id}", response_model=GoalResponse)
def update_goal(
    goal_id: ResourceId,
    payload: UpdateGoalRequest,
    principal: SessionPrincipal,
    goals: GoalServiceDep,
) -> GoalResponse:
    return GoalResponse.from_domain(
        goals.update_goal(principal.user_id, goal_id, payload.changes())
    )


@router.post("/{goal_id}/archive", response_model=GoalResponse)
def archive_goal(
    goal_id: ResourceId, principal: SessionPrincipal, goals: GoalServiceDep
) -> GoalResponse:
    return GoalResponse.from_domain(goals.archive_goal(principal.user_id, goal_id))


@router.delete("/{goal_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_goal(
    goal_id: ResourceId, principal: SessionPrincipal, goals: GoalServiceDep
) -> Response:
    goals.delete_goal(principal.user_id, goal_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
