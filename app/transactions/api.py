"""HTTP adapter for transactions."""

import datetime as dt
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from app.accounts.infrastructure import SqlAlchemyAccountRepository
from app.categories.infrastructure import SqlAlchemyCategoryRepository
from app.core.api import MAX_DB_INTEGER, ReferenceId, ResourceId
from app.core.clock import Clock
from app.core.db import SessionDep
from app.currencies.domain import Currency, Money, get_currency
from app.currencies.infrastructure import SqlAlchemyExchangeRateRepository
from app.currencies.service import ExchangeRateService
from app.identity.api import ClockDep, TransactionsReader, TransactionsWriter
from app.identity.domain import Principal
from app.identity.infrastructure import SqlAlchemyUserRepository
from app.transactions.domain import Entry, Transaction, TransactionKind, TransactionSource
from app.transactions.infrastructure import SqlAlchemyTransactionRepository
from app.transactions.service import MAX_PAGE_SIZE, TransactionInput, TransactionService

router = APIRouter(prefix="/v1/transactions", tags=["transactions"])

# Generous transport limits; the exact rules (and their messages) live in the service.
_TEXT_LIMIT = 200
_NOTES_LIMIT = 4000
_AMOUNT_LIMIT = 40
_MAX_BATCH_SIZE = 100

DecimalAmount = Annotated[str, Field(min_length=1, max_length=_AMOUNT_LIMIT)]


# --- Schemas -----------------------------------------------------------------------------


class EntryResponse(BaseModel):
    account_id: int
    currency: str
    # Signed, in the account currency.
    amount: str
    # Signed, in the user's base currency, valued when the transaction was written.
    amount_base: str

    @classmethod
    def from_domain(cls, entry: Entry, base: Currency) -> "EntryResponse":
        return cls(
            account_id=entry.account_id,
            currency=entry.currency,
            amount=Money(entry.amount, get_currency(entry.currency)).to_decimal_string(),
            amount_base=Money(entry.amount_base, base).to_decimal_string(),
        )


class TransactionResponse(BaseModel):
    id: int
    kind: TransactionKind
    occurred_on: dt.date
    description: str
    payee: str | None
    notes: str | None
    category_id: int | None
    group_id: str | None
    source: TransactionSource
    source_ref: str | None
    entries: list[EntryResponse]

    @classmethod
    def from_domain(cls, transaction: Transaction, base: Currency) -> "TransactionResponse":
        return cls(
            id=transaction.id,
            kind=transaction.kind,
            occurred_on=transaction.occurred_on,
            description=transaction.description,
            payee=transaction.payee,
            notes=transaction.notes,
            category_id=transaction.category_id,
            group_id=transaction.group_id,
            source=transaction.source,
            source_ref=transaction.source_ref,
            entries=[EntryResponse.from_domain(entry, base) for entry in transaction.entries],
        )


class TransactionPageResponse(BaseModel):
    items: list[TransactionResponse]
    # Pass as `cursor` to get the next page; null on the last page.
    next_cursor: str | None


class BatchResponse(BaseModel):
    group_id: str
    transactions: list[TransactionResponse]


class _TransactionRequest(BaseModel):
    # Unknown fields are errors: e.g. a category on a transfer must not be silently ignored.
    model_config = ConfigDict(extra="forbid")

    # Defaults to today in the user's timezone.
    occurred_on: dt.date | None = None
    description: str = Field(max_length=_TEXT_LIMIT)
    payee: str | None = Field(default=None, max_length=_TEXT_LIMIT)
    notes: str | None = Field(default=None, max_length=_NOTES_LIMIT)
    source_ref: str | None = Field(default=None, max_length=_TEXT_LIMIT)

    def to_input(self) -> TransactionInput:
        values = self.model_dump()
        return TransactionInput(**{**values, "kind": TransactionKind(values["kind"])})


class CategorizedTransactionRequest(_TransactionRequest):
    kind: Literal["income", "expense", "refund"]
    account_id: ReferenceId
    category_id: ReferenceId
    # Positive; the kind sets the sign.
    amount: DecimalAmount


class TransferRequest(_TransactionRequest):
    kind: Literal["transfer"]
    from_account_id: ReferenceId
    to_account_id: ReferenceId
    # Positive, in the currency of the source account.
    amount: DecimalAmount
    # In the currency of the target account; required when the currencies differ.
    to_amount: DecimalAmount | None = None


class AdjustmentRequest(_TransactionRequest):
    kind: Literal["adjustment"]
    account_id: ReferenceId
    # Signed and non-zero.
    amount: DecimalAmount


TransactionRequest = Annotated[
    CategorizedTransactionRequest | TransferRequest | AdjustmentRequest,
    Field(discriminator="kind"),
]


class BatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transactions: list[TransactionRequest] = Field(min_length=1, max_length=_MAX_BATCH_SIZE)


class UpdateTransactionRequest(BaseModel):
    """Partial update with the fields of the transaction's kind. The kind cannot change."""

    model_config = ConfigDict(extra="forbid")

    occurred_on: dt.date | None = None
    description: str | None = Field(default=None, max_length=_TEXT_LIMIT)
    payee: str | None = Field(default=None, max_length=_TEXT_LIMIT)
    notes: str | None = Field(default=None, max_length=_NOTES_LIMIT)
    source_ref: str | None = Field(default=None, max_length=_TEXT_LIMIT)
    account_id: ReferenceId | None = None
    category_id: ReferenceId | None = None
    from_account_id: ReferenceId | None = None
    to_account_id: ReferenceId | None = None
    amount: DecimalAmount | None = None
    to_amount: DecimalAmount | None = None

    @model_validator(mode="after")
    def _reject_null_for_required_fields(self) -> "UpdateTransactionRequest":
        for field in ("occurred_on", "description", "amount"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self

    def changes(self) -> dict[str, Any]:
        return self.model_dump(exclude_unset=True)


# --- Dependencies ------------------------------------------------------------------------


def build_transaction_service(session: Session, clock: Clock) -> TransactionService:
    """Wire the service on a session (also used by other adapters and the CLI)."""
    return TransactionService(
        transactions=SqlAlchemyTransactionRepository(session),
        accounts=SqlAlchemyAccountRepository(session),
        categories=SqlAlchemyCategoryRepository(session),
        users=SqlAlchemyUserRepository(session),
        rates=ExchangeRateService(rates=SqlAlchemyExchangeRateRepository(session), clock=clock),
        clock=clock,
    )


def get_transaction_service(session: SessionDep, clock: ClockDep) -> TransactionService:
    return build_transaction_service(session, clock)


TransactionServiceDep = Annotated[TransactionService, Depends(get_transaction_service)]


def source_for(principal: Principal) -> TransactionSource:
    """Interactive sessions record `manual`; API keys record `api`."""
    return TransactionSource.API if principal.auth_method == "api_key" else TransactionSource.MANUAL


# --- Routes ------------------------------------------------------------------------------


@router.get("", response_model=TransactionPageResponse)
def list_transactions(
    principal: TransactionsReader,
    transactions: TransactionServiceDep,
    start: Annotated[dt.date | None, Query(alias="from")] = None,
    end: Annotated[dt.date | None, Query(alias="to")] = None,
    account_id: Annotated[int | None, Query(ge=1, le=MAX_DB_INTEGER)] = None,
    category_id: Annotated[
        int | None, Query(ge=1, le=MAX_DB_INTEGER, description="Includes child categories")
    ] = None,
    kind: TransactionKind | None = None,
    q: Annotated[
        str | None, Query(max_length=_TEXT_LIMIT, description="Description, payee or notes")
    ] = None,
    min_amount: Annotated[
        str | None, Query(max_length=_AMOUNT_LIMIT, description="Absolute, base currency")
    ] = None,
    max_amount: Annotated[
        str | None, Query(max_length=_AMOUNT_LIMIT, description="Absolute, base currency")
    ] = None,
    group_id: Annotated[str | None, Query(max_length=36)] = None,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = 50,
) -> TransactionPageResponse:
    page, next_cursor = transactions.search(
        principal.user_id,
        start=start,
        end=end,
        account_id=account_id,
        category_id=category_id,
        kind=kind,
        text=q,
        min_amount=min_amount,
        max_amount=max_amount,
        group_id=group_id,
        cursor=cursor,
        limit=limit,
    )
    base = transactions.base_currency(principal.user_id)
    return TransactionPageResponse(
        items=[TransactionResponse.from_domain(item, base) for item in page],
        next_cursor=next_cursor,
    )


@router.post("", response_model=TransactionResponse, status_code=status.HTTP_201_CREATED)
def create_transaction(
    payload: Annotated[TransactionRequest, Body()],
    principal: TransactionsWriter,
    transactions: TransactionServiceDep,
) -> TransactionResponse:
    transaction = transactions.create_transaction(
        principal.user_id, payload.to_input(), source=source_for(principal)
    )
    return TransactionResponse.from_domain(
        transaction, transactions.base_currency(principal.user_id)
    )


@router.post("/batch", response_model=BatchResponse, status_code=status.HTTP_201_CREATED)
def create_batch(
    payload: BatchRequest, principal: TransactionsWriter, transactions: TransactionServiceDep
) -> BatchResponse:
    group_id, created = transactions.create_batch(
        principal.user_id,
        [item.to_input() for item in payload.transactions],
        source=source_for(principal),
    )
    base = transactions.base_currency(principal.user_id)
    return BatchResponse(
        group_id=group_id,
        transactions=[TransactionResponse.from_domain(item, base) for item in created],
    )


@router.get("/{transaction_id}", response_model=TransactionResponse)
def read_transaction(
    transaction_id: ResourceId, principal: TransactionsReader, transactions: TransactionServiceDep
) -> TransactionResponse:
    transaction = transactions.get_transaction(principal.user_id, transaction_id)
    return TransactionResponse.from_domain(
        transaction, transactions.base_currency(principal.user_id)
    )


@router.patch("/{transaction_id}", response_model=TransactionResponse)
def update_transaction(
    transaction_id: ResourceId,
    payload: UpdateTransactionRequest,
    principal: TransactionsWriter,
    transactions: TransactionServiceDep,
) -> TransactionResponse:
    transaction = transactions.update_transaction(
        principal.user_id, transaction_id, payload.changes()
    )
    return TransactionResponse.from_domain(
        transaction, transactions.base_currency(principal.user_id)
    )


@router.delete("/{transaction_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_transaction(
    transaction_id: ResourceId,
    principal: TransactionsWriter,
    transactions: TransactionServiceDep,
    delete_group: bool = False,
) -> Response:
    transactions.delete_transaction(principal.user_id, transaction_id, delete_group=delete_group)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
