"""HTTP adapter for loans."""

import datetime as dt
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from app.accounts.infrastructure import SqlAlchemyAccountRepository
from app.categories.infrastructure import SqlAlchemyCategoryRepository
from app.core.api import ReferenceId, ResourceId
from app.core.clock import Clock
from app.core.db import SessionDep
from app.currencies.domain import Currency, Money
from app.identity.api import ClockDep, ReportsReader, SessionPrincipal
from app.identity.infrastructure import SqlAlchemyUserRepository
from app.loans.domain import MAX_INSTALLMENTS
from app.loans.infrastructure import SqlAlchemyLoanLedger, SqlAlchemyLoanRepository
from app.loans.service import Installment, LoanInput, LoanService, LoanStatus, LoanSummary
from app.recurrences.api import build_recurrence_service
from app.recurrences.infrastructure import SqlAlchemyRecurrenceRepository

router = APIRouter(prefix="/v1/loans", tags=["loans"])

_TEXT_LIMIT = 200
_AMOUNT_LIMIT = 40

DecimalAmount = Annotated[str, Field(min_length=1, max_length=_AMOUNT_LIMIT)]
InstallmentCount = Annotated[int, Field(ge=1, le=MAX_INSTALLMENTS)]


# --- Schemas -----------------------------------------------------------------------------


class InstallmentResponse(BaseModel):
    number: int
    due_on: dt.date


class LastDueResponse(InstallmentResponse):
    # Whether an expense in the loan's category was recorded in that month.
    registered: bool


class LoanResponse(BaseModel):
    id: int
    name: str
    # Total debited per installment, in the base currency.
    installment_amount: str
    installments_total: int
    first_due_on: dt.date
    category_id: int
    category_name: str
    account_id: int | None
    is_archived: bool
    # Installments due by today (by calendar) and the ones left.
    paid: int
    remaining: int
    last_installment_on: dt.date
    # Remaining × installment: approximate, not the bank's balance.
    pending_amount: str
    next_installment: InstallmentResponse | None
    # The last installment due by today ("Cuota de noviembre registrada / sin registrar").
    last_due: LastDueResponse | None
    # The recurrence that lists the installments in upcoming payments.
    recurrence_id: int | None

    @classmethod
    def from_domain(cls, item: LoanStatus, base: Currency) -> "LoanResponse":
        def installment(value: Installment | None) -> InstallmentResponse | None:
            if value is None:
                return None
            return InstallmentResponse(number=value.number, due_on=value.due_on)

        loan = item.loan
        return cls(
            id=loan.id,
            name=loan.name,
            installment_amount=Money(loan.installment_amount, base).to_decimal_string(),
            installments_total=loan.installments_total,
            first_due_on=loan.first_due_on,
            category_id=item.category.id,
            category_name=item.category.name,
            account_id=loan.account_id,
            is_archived=loan.is_archived,
            paid=item.paid,
            remaining=item.remaining,
            last_installment_on=loan.last_due_on,
            pending_amount=Money(item.pending_amount, base).to_decimal_string(),
            next_installment=installment(item.next_installment),
            last_due=(
                LastDueResponse(
                    number=item.last_due.number,
                    due_on=item.last_due.due_on,
                    registered=bool(item.last_due_registered),
                )
                if item.last_due is not None
                else None
            ),
            recurrence_id=item.recurrence_id,
        )


class LoanListResponse(BaseModel):
    currency: str
    # Installments per month of the active, unfinished loans.
    monthly_total: str
    # Average monthly income of the last three complete months; null without income.
    average_income: str | None
    # monthly_total as a rounded percentage of average_income.
    income_percent: int | None
    loans: list[LoanResponse]

    @classmethod
    def from_domain(cls, summary: LoanSummary) -> "LoanListResponse":
        base = summary.currency
        return cls(
            currency=base.code,
            monthly_total=Money(summary.monthly_total, base).to_decimal_string(),
            average_income=(
                Money(summary.average_income, base).to_decimal_string()
                if summary.average_income is not None
                else None
            ),
            income_percent=summary.income_percent,
            loans=[LoanResponse.from_domain(item, base) for item in summary.loans],
        )


class CreateLoanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=_TEXT_LIMIT)
    # Positive decimal string in the base currency.
    installment_amount: DecimalAmount
    installments_total: InstallmentCount
    # Its day is the payment day of every installment.
    first_due_on: dt.date
    # An expense category inside a group, e.g. Créditos > Vehículo; one active loan each.
    category_id: ReferenceId
    # The account that pays (for upcoming payments).
    account_id: ReferenceId | None = None
    # "Agregar a próximos pagos": also create a monthly recurrence for the installments, from
    # the next one due (needs account_id).
    add_to_upcoming: bool = False


class UpdateLoanRequest(BaseModel):
    """Partial update: only the fields present in the body change."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, max_length=_TEXT_LIMIT)
    installment_amount: DecimalAmount | None = None
    installments_total: InstallmentCount | None = None
    first_due_on: dt.date | None = None
    category_id: ReferenceId | None = None
    # null removes the paying account.
    account_id: ReferenceId | None = None

    @model_validator(mode="after")
    def _reject_null_for_required_fields(self) -> "UpdateLoanRequest":
        required = (
            "name",
            "installment_amount",
            "installments_total",
            "first_due_on",
            "category_id",
        )
        for field in required:
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self

    def changes(self) -> dict[str, Any]:
        return self.model_dump(exclude_unset=True)


# --- Dependencies ------------------------------------------------------------------------


def build_loan_service(session: Session, clock: Clock) -> LoanService:
    """Wire the service on a session (also used by other adapters)."""
    return LoanService(
        loans=SqlAlchemyLoanRepository(session),
        accounts=SqlAlchemyAccountRepository(session),
        categories=SqlAlchemyCategoryRepository(session),
        users=SqlAlchemyUserRepository(session),
        ledger=SqlAlchemyLoanLedger(session),
        clock=clock,
        recurrences=SqlAlchemyRecurrenceRepository(session),
    )


def get_loan_service(session: SessionDep, clock: ClockDep) -> LoanService:
    return build_loan_service(session, clock)


LoanServiceDep = Annotated[LoanService, Depends(get_loan_service)]


def _present(loans: LoanService, user_id: int, loan_id: int) -> LoanResponse:
    return LoanResponse.from_domain(
        loans.get_status(user_id, loan_id), loans.base_currency(user_id)
    )


# --- Routes ------------------------------------------------------------------------------


@router.get("", response_model=LoanListResponse)
def list_loans(
    principal: ReportsReader, loans: LoanServiceDep, include_archived: bool = False
) -> LoanListResponse:
    return LoanListResponse.from_domain(
        loans.summary(principal.user_id, include_archived=include_archived)
    )


@router.post("", response_model=LoanResponse, status_code=status.HTTP_201_CREATED)
def create_loan(
    payload: CreateLoanRequest,
    principal: SessionPrincipal,
    loans: LoanServiceDep,
    session: SessionDep,
    clock: ClockDep,
) -> LoanResponse:
    loan = loans.create_loan(
        principal.user_id, LoanInput(**payload.model_dump(exclude={"add_to_upcoming"}))
    )
    if payload.add_to_upcoming:
        # Same unit of work: the loan is not created if its recurrence cannot be.
        build_recurrence_service(session, clock).create_for_loan(principal.user_id, loan)
    return _present(loans, principal.user_id, loan.id)


@router.patch("/{loan_id}", response_model=LoanResponse)
def update_loan(
    loan_id: ResourceId,
    payload: UpdateLoanRequest,
    principal: SessionPrincipal,
    loans: LoanServiceDep,
) -> LoanResponse:
    loan = loans.update_loan(principal.user_id, loan_id, payload.changes())
    return _present(loans, principal.user_id, loan.id)


@router.post("/{loan_id}/archive", response_model=LoanResponse)
def archive_loan(
    loan_id: ResourceId, principal: SessionPrincipal, loans: LoanServiceDep
) -> LoanResponse:
    loan = loans.archive_loan(principal.user_id, loan_id)
    return _present(loans, principal.user_id, loan.id)


@router.delete("/{loan_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_loan(
    loan_id: ResourceId, principal: SessionPrincipal, loans: LoanServiceDep
) -> Response:
    loans.delete_loan(principal.user_id, loan_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
