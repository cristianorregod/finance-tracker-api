"""HTTP adapter for recurrences: templates and their occurrences."""

import datetime as dt
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, Path, Query, Response, status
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
    SqlAlchemyMatchCandidateReader,
    SqlAlchemyOccurrenceRepository,
    SqlAlchemyRecurrenceRepository,
)
from app.recurrences.service import (
    ConfirmInput,
    RecurrenceInput,
    RecurrenceService,
    RecurrenceView,
    UpcomingReport,
    UpcomingService,
)
from app.reports.api import build_report_service
from app.transactions.api import TransactionResponse, build_transaction_service

router = APIRouter(prefix="/v1/recurrences", tags=["recurrences"])
upcoming_router = APIRouter(prefix="/v1/reports", tags=["recurrences"])

_TEXT_LIMIT = 200
_NOTES_LIMIT = 4000
_AMOUNT_LIMIT = 40

DecimalAmount = Annotated[str, Field(min_length=1, max_length=_AMOUNT_LIMIT)]
DayOfMonth = Annotated[int, Field(ge=1, le=31)]
DueDate = Annotated[dt.date, Path(description="Due date of the occurrence")]
# Longest look-ahead of upcoming payments.
MAX_UPCOMING_DAYS = 92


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


class UpcomingMatchResponse(BaseModel):
    """A recorded transaction that looks like the occurrence ("Parece registrado"): confirm
    with its ``transaction_id`` to link it ("Es este")."""

    transaction_id: int
    occurred_on: dt.date
    amount: str
    description: str


class UpcomingInstallmentResponse(BaseModel):
    # "Cuota 28 de 60".
    number: int
    total: int


class UpcomingItemResponse(BaseModel):
    type: Literal["recurrence", "card_payment"]
    due_on: dt.date
    # The date passed and it is still pending ("Atrasado").
    overdue: bool
    name: str
    # Positive, in `currency`: the template amount, or what is due on the card.
    amount: str
    currency: str
    is_estimate: bool
    # The account of the template, or the card.
    account_id: int
    # Recurrences only.
    recurrence_id: int | None = None
    kind: RecurrenceKind | None = None
    to_account_id: int | None = None
    category_id: int | None = None
    loan_id: int | None = None
    installment: UpcomingInstallmentResponse | None = None
    match: UpcomingMatchResponse | None = None
    # Card payments only.
    statement_on: dt.date | None = None


class UpcomingResponse(BaseModel):
    on: dt.date
    start: dt.date = Field(serialization_alias="from")
    end: dt.date = Field(serialization_alias="to")
    # By due date: overdue first.
    items: list[UpcomingItemResponse]

    @classmethod
    def from_domain(cls, report: UpcomingReport) -> "UpcomingResponse":
        items = []
        for occurrence in report.occurrences:
            values = occurrence.recurrence.values
            match = occurrence.match
            loan = occurrence.loan
            number = occurrence.installment_number
            items.append(
                UpcomingItemResponse(
                    type="recurrence",
                    due_on=occurrence.due_on,
                    overdue=occurrence.due_on < report.today,
                    name=values.name,
                    amount=Money(values.amount, occurrence.currency).to_decimal_string(),
                    currency=occurrence.currency.code,
                    is_estimate=values.is_estimate,
                    account_id=values.account_id,
                    recurrence_id=occurrence.recurrence.id,
                    kind=values.kind,
                    to_account_id=values.to_account_id,
                    category_id=values.category_id,
                    loan_id=values.loan_id,
                    installment=(
                        UpcomingInstallmentResponse(number=number, total=loan.installments_total)
                        if loan is not None and number is not None
                        else None
                    ),
                    match=(
                        UpcomingMatchResponse(
                            transaction_id=match.transaction_id,
                            occurred_on=match.occurred_on,
                            amount=Money(match.amount, occurrence.currency).to_decimal_string(),
                            description=match.description,
                        )
                        if match is not None
                        else None
                    ),
                )
            )
        for statement in report.card_payments:
            assert statement.due_on is not None
            items.append(
                UpcomingItemResponse(
                    type="card_payment",
                    due_on=statement.due_on,
                    overdue=statement.due_on < report.today,
                    name=statement.account.name,
                    amount=statement.amount_due.to_decimal_string(),
                    currency=statement.account.currency,
                    is_estimate=True,
                    account_id=statement.account.id,
                    statement_on=statement.statement_on,
                )
            )
        items.sort(key=lambda item: (item.due_on, item.type != "recurrence", item.name))
        return cls(on=report.today, start=report.start, end=report.end, items=items)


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


def get_upcoming_service(session: SessionDep, clock: ClockDep) -> UpcomingService:
    return UpcomingService(
        recurrences=SqlAlchemyRecurrenceRepository(session),
        occurrences=SqlAlchemyOccurrenceRepository(session),
        candidates=SqlAlchemyMatchCandidateReader(session),
        accounts=SqlAlchemyAccountRepository(session),
        loans=SqlAlchemyLoanRepository(session),
        cards=build_report_service(session, clock),
        users=SqlAlchemyUserRepository(session),
        clock=clock,
    )


UpcomingServiceDep = Annotated[UpcomingService, Depends(get_upcoming_service)]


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


@upcoming_router.get("/upcoming", response_model=UpcomingResponse)
def read_upcoming(
    principal: ReportsReader,
    upcoming: UpcomingServiceDep,
    days: Annotated[int, Query(ge=1, le=MAX_UPCOMING_DAYS)] = 30,
) -> UpcomingResponse:
    """Pending occurrences from 60 days ago to ``days`` ahead (with a possible match) and the
    estimated card payments, by date."""
    return UpcomingResponse.from_domain(upcoming.upcoming(principal.user_id, days))
