"""HTTP adapter for recurrences: templates and their occurrences."""

import datetime as dt
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Path, Response, status
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from app.accounts.infrastructure import SqlAlchemyAccountRepository
from app.categories.infrastructure import SqlAlchemyCategoryRepository
from app.core.api import ReferenceId, ResourceId
from app.core.clock import Clock
from app.core.db import SessionDep
from app.currencies.domain import Money
from app.identity.api import ClockDep, ReportsReader, SessionPrincipal, TransactionsWriter
from app.identity.infrastructure import SqlAlchemyUserRepository
from app.loans.infrastructure import SqlAlchemyLoanRepository
from app.recurrences.domain import Frequency, Occurrence, OccurrenceStatus, RecurrenceKind
from app.recurrences.infrastructure import (
    SqlAlchemyOccurrenceRepository,
    SqlAlchemyRecurrenceRepository,
)
from app.recurrences.service import (
    ConfirmInput,
    RecurrenceInput,
    RecurrenceService,
    RecurrenceView,
)
from app.transactions.api import TransactionResponse, build_transaction_service

router = APIRouter(prefix="/v1/recurrences", tags=["recurrences"])

_TEXT_LIMIT = 200
_NOTES_LIMIT = 4000
_AMOUNT_LIMIT = 40

DecimalAmount = Annotated[str, Field(min_length=1, max_length=_AMOUNT_LIMIT)]
DayOfMonth = Annotated[int, Field(ge=1, le=31)]
DueDate = Annotated[dt.date, Path(description="Due date of the occurrence")]


# --- Schemas -----------------------------------------------------------------------------


class RecurrenceResponse(BaseModel):
    id: int
    name: str
    kind: RecurrenceKind
    # In the currency of the account.
    amount: str
    currency: str
    # Shown with "≈".
    is_estimate: bool
    account_id: int
    to_account_id: int | None
    category_id: int | None
    description: str | None
    payee: str | None
    frequency: Frequency
    anchor_on: dt.date
    ends_on: dt.date | None
    # monthly: one day, semimonthly: two; 31 means the last day of the month.
    days_of_month: list[int]
    loan_id: int | None
    is_active: bool
    # The first occurrence on or after today (resolved or not).
    next_due_on: dt.date | None

    @classmethod
    def from_view(cls, view: RecurrenceView) -> "RecurrenceResponse":
        values = view.recurrence.values
        return cls(
            id=view.recurrence.id,
            name=values.name,
            kind=values.kind,
            amount=Money(values.amount, view.currency).to_decimal_string(),
            currency=view.currency.code,
            is_estimate=values.is_estimate,
            account_id=values.account_id,
            to_account_id=values.to_account_id,
            category_id=values.category_id,
            description=values.description,
            payee=values.payee,
            frequency=values.schedule.frequency,
            anchor_on=values.schedule.anchor_on,
            ends_on=values.schedule.ends_on,
            days_of_month=list(values.schedule.days_of_month),
            loan_id=values.loan_id,
            is_active=values.is_active,
            next_due_on=view.next_due_on,
        )


class CreateRecurrenceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=_TEXT_LIMIT)
    kind: RecurrenceKind
    # Positive decimal string in the account currency.
    amount: DecimalAmount
    is_estimate: bool = False
    # The account of income and expenses, or the source of a transfer.
    account_id: ReferenceId
    # Transfers only (contributions to a fund or to savings).
    to_account_id: ReferenceId | None = None
    # Income and expenses only, with the same rules as transactions.
    category_id: ReferenceId | None = None
    # Copied to the movement; the name is used when it is empty.
    description: str | None = Field(default=None, max_length=_TEXT_LIMIT)
    payee: str | None = Field(default=None, max_length=_TEXT_LIMIT)
    frequency: Frequency
    # The first occurrence (sets the weekday or the day of the year).
    anchor_on: dt.date
    ends_on: dt.date | None = None
    # monthly: one day (default: the anchor's), semimonthly: two (e.g. [15, 31]).
    days_of_month: list[DayOfMonth] = Field(default=[], max_length=2)
    loan_id: ReferenceId | None = None
    is_active: bool = True


class UpdateRecurrenceRequest(BaseModel):
    """Partial update: only the fields present in the body change; null clears a field."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, max_length=_TEXT_LIMIT)
    kind: RecurrenceKind | None = None
    amount: DecimalAmount | None = None
    is_estimate: bool | None = None
    account_id: ReferenceId | None = None
    to_account_id: ReferenceId | None = None
    category_id: ReferenceId | None = None
    description: str | None = Field(default=None, max_length=_TEXT_LIMIT)
    payee: str | None = Field(default=None, max_length=_TEXT_LIMIT)
    frequency: Frequency | None = None
    anchor_on: dt.date | None = None
    ends_on: dt.date | None = None
    days_of_month: list[DayOfMonth] | None = Field(default=None, max_length=2)
    loan_id: ReferenceId | None = None
    is_active: bool | None = None

    @model_validator(mode="after")
    def _reject_null_for_required_fields(self) -> "UpdateRecurrenceRequest":
        required = (
            "name",
            "kind",
            "amount",
            "is_estimate",
            "account_id",
            "frequency",
            "anchor_on",
            "days_of_month",
            "is_active",
        )
        for field in required:
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self

    def changes(self) -> dict[str, Any]:
        return self.model_dump(exclude_unset=True)


class ConfirmOccurrenceRequest(BaseModel):
    """Either ``transaction_id`` (link a movement already recorded, "Es este") or the changes
    for the new movement; an empty body creates it as the template says."""

    model_config = ConfigDict(extra="forbid")

    transaction_id: ReferenceId | None = None
    amount: DecimalAmount | None = None
    # Transfers between accounts in different currencies.
    to_amount: DecimalAmount | None = None
    # Defaults to the due date.
    occurred_on: dt.date | None = None
    description: str | None = Field(default=None, max_length=_TEXT_LIMIT)
    notes: str | None = Field(default=None, max_length=_NOTES_LIMIT)


class OccurrenceResponse(BaseModel):
    recurrence_id: int
    due_on: dt.date
    status: OccurrenceStatus
    transaction_id: int | None

    @classmethod
    def from_domain(cls, occurrence: Occurrence) -> "OccurrenceResponse":
        return cls(
            recurrence_id=occurrence.recurrence_id,
            due_on=occurrence.due_on,
            status=occurrence.status,
            transaction_id=occurrence.transaction_id,
        )


class ConfirmedOccurrenceResponse(OccurrenceResponse):
    # The created or linked movement.
    transaction: TransactionResponse


# --- Dependencies ------------------------------------------------------------------------


def build_recurrence_service(session: Session, clock: Clock) -> RecurrenceService:
    """Wire the service on a session (also used by other adapters)."""
    return RecurrenceService(
        recurrences=SqlAlchemyRecurrenceRepository(session),
        occurrences=SqlAlchemyOccurrenceRepository(session),
        accounts=SqlAlchemyAccountRepository(session),
        categories=SqlAlchemyCategoryRepository(session),
        loans=SqlAlchemyLoanRepository(session),
        transactions=build_transaction_service(session, clock),
        users=SqlAlchemyUserRepository(session),
        clock=clock,
    )


def get_recurrence_service(session: SessionDep, clock: ClockDep) -> RecurrenceService:
    return build_recurrence_service(session, clock)


RecurrenceServiceDep = Annotated[RecurrenceService, Depends(get_recurrence_service)]


# --- Routes ------------------------------------------------------------------------------


@router.get("", response_model=list[RecurrenceResponse])
def list_recurrences(
    principal: ReportsReader, recurrences: RecurrenceServiceDep
) -> list[RecurrenceResponse]:
    return [
        RecurrenceResponse.from_view(view)
        for view in recurrences.list_recurrences(principal.user_id)
    ]


@router.post("", response_model=RecurrenceResponse, status_code=status.HTTP_201_CREATED)
def create_recurrence(
    payload: CreateRecurrenceRequest, principal: SessionPrincipal, recurrences: RecurrenceServiceDep
) -> RecurrenceResponse:
    recurrence = recurrences.create(principal.user_id, RecurrenceInput(**payload.model_dump()))
    return RecurrenceResponse.from_view(recurrences.get_view(principal.user_id, recurrence.id))


@router.patch("/{recurrence_id}", response_model=RecurrenceResponse)
def update_recurrence(
    recurrence_id: ResourceId,
    payload: UpdateRecurrenceRequest,
    principal: SessionPrincipal,
    recurrences: RecurrenceServiceDep,
) -> RecurrenceResponse:
    recurrence = recurrences.update(principal.user_id, recurrence_id, payload.changes())
    return RecurrenceResponse.from_view(recurrences.get_view(principal.user_id, recurrence.id))


@router.delete("/{recurrence_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_recurrence(
    recurrence_id: ResourceId, principal: SessionPrincipal, recurrences: RecurrenceServiceDep
) -> Response:
    """Delete the template and its occurrences; the movements it created stay."""
    recurrences.delete(principal.user_id, recurrence_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{recurrence_id}/occurrences/{due_on}/confirm",
    response_model=ConfirmedOccurrenceResponse,
    status_code=status.HTTP_201_CREATED,
)
def confirm_occurrence(
    recurrence_id: ResourceId,
    due_on: DueDate,
    principal: TransactionsWriter,
    recurrences: RecurrenceServiceDep,
    payload: Annotated[ConfirmOccurrenceRequest | None, Body()] = None,
) -> ConfirmedOccurrenceResponse:
    """Create the movement (``source=recurrence``) or link an existing one. 409 when the
    occurrence is already resolved."""
    data = ConfirmInput(**payload.model_dump()) if payload is not None else ConfirmInput()
    confirmed = recurrences.confirm(principal.user_id, recurrence_id, due_on, data)
    base = recurrences.base_currency(principal.user_id)
    return ConfirmedOccurrenceResponse(
        **OccurrenceResponse.from_domain(confirmed.occurrence).model_dump(),
        transaction=TransactionResponse.from_domain(confirmed.transaction, base),
    )


@router.post(
    "/{recurrence_id}/occurrences/{due_on}/skip",
    response_model=OccurrenceResponse,
    status_code=status.HTTP_201_CREATED,
)
def skip_occurrence(
    recurrence_id: ResourceId,
    due_on: DueDate,
    principal: TransactionsWriter,
    recurrences: RecurrenceServiceDep,
) -> OccurrenceResponse:
    return OccurrenceResponse.from_domain(
        recurrences.skip(principal.user_id, recurrence_id, due_on)
    )


@router.delete("/{recurrence_id}/occurrences/{due_on}", status_code=status.HTTP_204_NO_CONTENT)
def undo_occurrence(
    recurrence_id: ResourceId,
    due_on: DueDate,
    principal: TransactionsWriter,
    recurrences: RecurrenceServiceDep,
) -> Response:
    """Make a skipped or confirmed occurrence pending again; its movement, if any, stays."""
    recurrences.undo(principal.user_id, recurrence_id, due_on)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
