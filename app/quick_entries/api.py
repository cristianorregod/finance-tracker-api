"""HTTP adapter for quick entries (iPhone Shortcuts: dictation and Apple Pay)."""

import datetime as dt
import hashlib
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Response, status
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.accounts.infrastructure import SqlAlchemyAccountRepository
from app.categories.infrastructure import SqlAlchemyCategoryRepository
from app.core.db import SessionDep
from app.currencies.domain import Currency
from app.currencies.infrastructure import SqlAlchemyExchangeRateRepository
from app.currencies.service import ExchangeRateService
from app.identity.api import ClockDep, TransactionsWriter
from app.identity.infrastructure import SqlAlchemyUserRepository
from app.quick_entries.domain import QuickEntryPlan, QuickEntryRequest
from app.quick_entries.infrastructure import (
    SqlAlchemyIdempotencyStore,
    SqlAlchemyQuickEntryHistory,
)
from app.quick_entries.parser import AccountMatch, CategoryMatch
from app.quick_entries.service import IdempotencyService, QuickEntryService
from app.transactions.api import TransactionResponse, build_transaction_service
from app.transactions.domain import Transaction, TransactionKind

router = APIRouter(prefix="/v1/quick-entries", tags=["quick-entries"])

IDEMPOTENCY_SCOPE = "quick-entries"
_JSON = "application/json"


# --- Schemas -----------------------------------------------------------------------------


class QuickEntryBody(BaseModel):
    """Either ``text`` or the structured fields of an Apple Pay purchase, never both."""

    model_config = ConfigDict(extra="forbid")

    # A dictated or typed line, e.g. "45k almuerzo visa".
    text: str | None = Field(default=None, max_length=500)
    # As Shortcuts formats it, e.g. "$45.000,00"; text, never a JSON number.
    amount: str | None = Field(default=None, max_length=40)
    merchant: str | None = Field(default=None, max_length=200)
    # The card name shown in Wallet; matched against account aliases and names.
    card: str | None = Field(default=None, max_length=200)
    # Defaults to today in the user's timezone.
    date: dt.date | None = None

    @model_validator(mode="after")
    def _one_form(self) -> "QuickEntryBody":
        structured = (self.amount, self.merchant, self.card)
        if self.text is not None and any(value is not None for value in structured):
            raise ValueError("Send either text or amount/merchant/card, not both")
        if self.text is None and self.amount is None:
            raise ValueError("Send text, or an amount with an optional merchant and card")
        return self

    def to_domain(self) -> QuickEntryRequest:
        return QuickEntryRequest(
            text=self.text,
            amount=self.amount,
            merchant=self.merchant,
            card=self.card,
            occurred_on=self.date,
        )

    def fingerprint(self) -> str:
        return hashlib.sha256(self.model_dump_json().encode("utf-8")).hexdigest()


class ParsedEntryResponse(BaseModel):
    # income, expense or transfer.
    kind: TransactionKind
    # Positive, in the account currency (the source account of a transfer).
    amount: str
    currency: str
    occurred_on: dt.date
    description: str
    payee: str | None
    # The account of an income or expense; the source account of a transfer.
    account_id: int
    account_name: str
    account_match: AccountMatch
    # Null for transfers.
    category_id: int | None
    category_name: str | None
    category_match: CategoryMatch | None
    # Transfers only (null otherwise): the destination account and what it receives, equal
    # to `amount` when both accounts use the same currency.
    to_account_id: int | None
    to_account_name: str | None
    to_amount: str | None
    to_currency: str | None
    # Transfers between currencies: the amount sent (`amount`) or received (`to_amount`) was
    # estimated with the day's exchange rate. False otherwise.
    amount_estimated: bool
    to_amount_estimated: bool
    # The account was a default, the category the fallback or a transfer amount an estimate:
    # worth reviewing in the app.
    low_confidence: bool

    @classmethod
    def from_plan(cls, plan: QuickEntryPlan) -> "ParsedEntryResponse":
        return cls(
            kind=plan.kind,
            amount=plan.amount.to_decimal_string(),
            currency=plan.amount.currency.code,
            occurred_on=plan.occurred_on,
            description=plan.description,
            payee=plan.payee,
            account_id=plan.account.id,
            account_name=plan.account.name,
            account_match=plan.account_match,
            category_id=plan.category.id if plan.category else None,
            category_name=plan.category.name if plan.category else None,
            category_match=plan.category_match,
            to_account_id=plan.to_account.id if plan.to_account else None,
            to_account_name=plan.to_account.name if plan.to_account else None,
            to_amount=plan.to_amount.to_decimal_string() if plan.to_amount else None,
            to_currency=plan.to_amount.currency.code if plan.to_amount else None,
            amount_estimated=plan.amount_estimated,
            to_amount_estimated=plan.to_amount_estimated,
            low_confidence=plan.low_confidence,
        )


class QuickEntryPreviewResponse(BaseModel):
    # Short Spanish sentence for Siri.
    confirmation: str
    parsed: ParsedEntryResponse


class QuickEntryResponse(QuickEntryPreviewResponse):
    transaction: TransactionResponse

    @classmethod
    def build(
        cls, plan: QuickEntryPlan, transaction: Transaction, base: Currency
    ) -> "QuickEntryResponse":
        return cls(
            confirmation=plan.confirmation(),
            parsed=ParsedEntryResponse.from_plan(plan),
            transaction=TransactionResponse.from_domain(transaction, base),
        )


# --- Dependencies ------------------------------------------------------------------------


def get_quick_entry_service(session: SessionDep, clock: ClockDep) -> QuickEntryService:
    return QuickEntryService(
        accounts=SqlAlchemyAccountRepository(session),
        categories=SqlAlchemyCategoryRepository(session),
        history=SqlAlchemyQuickEntryHistory(session),
        transactions=build_transaction_service(session, clock),
        users=SqlAlchemyUserRepository(session),
        rates=ExchangeRateService(rates=SqlAlchemyExchangeRateRepository(session), clock=clock),
        clock=clock,
    )


def get_idempotency_service(session: SessionDep, clock: ClockDep) -> IdempotencyService:
    return IdempotencyService(store=SqlAlchemyIdempotencyStore(session), clock=clock)


QuickEntryServiceDep = Annotated[QuickEntryService, Depends(get_quick_entry_service)]
IdempotencyServiceDep = Annotated[IdempotencyService, Depends(get_idempotency_service)]
IdempotencyKey = Annotated[
    str | None,
    Header(
        alias="Idempotency-Key",
        min_length=1,
        max_length=255,
        pattern=r"^[\x21-\x7e]+$",
        description="Optional. Repeating it within 24 h returns the first response.",
    ),
]


# --- Routes ------------------------------------------------------------------------------


@router.post(
    "",
    response_model=QuickEntryResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        409: {"description": "The same Idempotency-Key is being processed"},
        422: {
            "description": (
                "No amount, no active account, unclear transfer accounts, no exchange rate "
                "to estimate a transfer, or a reused Idempotency-Key"
            )
        },
    },
)
def create_quick_entry(
    payload: QuickEntryBody,
    principal: TransactionsWriter,
    quick_entries: QuickEntryServiceDep,
    idempotency: IdempotencyServiceDep,
    idempotency_key: IdempotencyKey = None,
) -> Response:
    """Record a movement (an expense, an income or, from text, a transfer) from one line of
    text or an Apple Pay purchase and return a short confirmation for Siri. A repeated
    ``Idempotency-Key`` replays the first response."""
    request_hash = payload.fingerprint()
    if idempotency_key is not None:
        stored = idempotency.replay(
            principal.user_id, IDEMPOTENCY_SCOPE, idempotency_key, request_hash
        )
        if stored is not None:
            return Response(
                content=stored.body,
                status_code=stored.status_code,
                media_type=_JSON,
                headers={"Idempotent-Replayed": "true"},
            )

    plan, transaction = quick_entries.create(principal.user_id, payload.to_domain())
    base = quick_entries.base_currency(principal.user_id)
    content = QuickEntryResponse.build(plan, transaction, base).model_dump_json()
    if idempotency_key is not None:
        idempotency.remember(
            principal.user_id,
            IDEMPOTENCY_SCOPE,
            idempotency_key,
            request_hash,
            status_code=status.HTTP_201_CREATED,
            body=content,
        )
    return Response(content=content, status_code=status.HTTP_201_CREATED, media_type=_JSON)


@router.post("/preview", response_model=QuickEntryPreviewResponse)
def preview_quick_entry(
    payload: QuickEntryBody, principal: TransactionsWriter, quick_entries: QuickEntryServiceDep
) -> QuickEntryPreviewResponse:
    """Interpret an entry exactly like ``POST /v1/quick-entries`` without recording it."""
    plan = quick_entries.plan(principal.user_id, payload.to_domain())
    return QuickEntryPreviewResponse(
        confirmation=plan.confirmation(), parsed=ParsedEntryResponse.from_plan(plan)
    )
