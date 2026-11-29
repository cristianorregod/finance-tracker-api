"""HTTP adapter for accounts."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel, Field, model_validator

from app.accounts.domain import Account, AccountKind, AccountType
from app.accounts.infrastructure import SqlAlchemyAccountRepository
from app.accounts.service import AccountInput, AccountService
from app.core.api import ResourceId
from app.core.db import SessionDep
from app.currencies.domain import Currency, Money, get_currency
from app.funds.infrastructure import SqlAlchemyFundLinkRepository
from app.funds.service import FundAccountReferences
from app.goals.infrastructure import SqlAlchemyGoalRepository
from app.goals.service import GoalAccountReferences
from app.identity.api import AccountsReader, ClockDep, SessionPrincipal
from app.loans.infrastructure import SqlAlchemyLoanRepository
from app.loans.service import LoanAccountReferences
from app.recurrences.infrastructure import SqlAlchemyRecurrenceRepository
from app.recurrences.service import RecurrenceAccountReferences
from app.reports.api import ReportServiceDep
from app.reports.domain import AccountBalance
from app.reports.service import ReportService
from app.transactions.api import build_transaction_service
from app.transactions.infrastructure import SqlAlchemyAccountUsage

router = APIRouter(prefix="/v1/accounts", tags=["accounts"])

# Generous transport limits; the exact rules (and their messages) live in the service.
_TEXT_LIMIT = 200
_AMOUNT_LIMIT = 40
_MAX_SORT_ORDER = 1_000_000
_MAX_ALIASES = 20

# Words that identify the account in quick entries and Apple Pay card names, e.g. "visa".
Aliases = Annotated[
    list[Annotated[str, Field(max_length=_TEXT_LIMIT)]], Field(max_length=_MAX_ALIASES)
]


# --- Schemas -----------------------------------------------------------------------------


class AccountResponse(BaseModel):
    id: int
    name: str
    type: AccountType
    kind: AccountKind
    currency: str
    institution: str | None
    icon: str | None
    color: str | None
    include_in_net_worth: bool
    is_archived: bool
    sort_order: int
    credit_limit: str | None
    statement_day: int | None
    payment_due_day: int | None
    # Normalized: lowercase words without accents or punctuation.
    aliases: list[str]
    # Computed from the movements, never stored. In the account currency.
    balance: str
    # In the user's base currency at the most recent rate; null while there is no rate.
    balance_base: str | None
    # Credit cards with a limit only: limit + balance.
    available_credit: str | None

    @classmethod
    def from_domain(
        cls, account: Account, balance: AccountBalance, base: Currency
    ) -> "AccountResponse":
        credit_limit = (
            Money(account.credit_limit, get_currency(account.currency)).to_decimal_string()
            if account.credit_limit is not None
            else None
        )
        return cls(
            id=account.id,
            name=account.name,
            type=account.type,
            kind=account.kind,
            currency=account.currency,
            institution=account.institution,
            icon=account.icon,
            color=account.color,
            include_in_net_worth=account.include_in_net_worth,
            is_archived=account.is_archived,
            sort_order=account.sort_order,
            credit_limit=credit_limit,
            statement_day=account.statement_day,
            payment_due_day=account.payment_due_day,
            aliases=list(account.aliases),
            balance=balance.balance.to_decimal_string(),
            balance_base=(
                balance.balance_base.to_decimal_string()
                if balance.balance_base is not None
                else None
            ),
            available_credit=(
                balance.available_credit.to_decimal_string()
                if balance.available_credit is not None
                else None
            ),
        )


def _present(
    reports: ReportService, user_id: int, accounts: list[Account]
) -> list[AccountResponse]:
    balances = reports.account_balances(user_id, accounts)
    base = reports.base_currency(user_id)
    return [
        AccountResponse.from_domain(account, balances[account.id], base) for account in accounts
    ]


class CreateAccountRequest(BaseModel):
    name: str = Field(max_length=_TEXT_LIMIT)
    type: AccountType
    currency: str = Field(min_length=3, max_length=3)
    institution: str | None = Field(default=None, max_length=_TEXT_LIMIT)
    icon: str | None = Field(default=None, max_length=_TEXT_LIMIT)
    color: str | None = Field(default=None, max_length=_TEXT_LIMIT)
    include_in_net_worth: bool = True
    sort_order: int = Field(default=0, ge=0, le=_MAX_SORT_ORDER)
    # Credit cards only. Decimal string in the account currency, e.g. "5000000".
    credit_limit: str | None = Field(default=None, max_length=_AMOUNT_LIMIT)
    statement_day: int | None = Field(default=None, ge=1, le=31)
    payment_due_day: int | None = Field(default=None, ge=1, le=31)
    aliases: Aliases = []
    # Signed decimal string in the account currency (negative for card debt). A non-zero
    # value is recorded as an adjustment ("Saldo inicial") dated today.
    opening_balance: str | None = Field(default=None, max_length=_AMOUNT_LIMIT)


class UpdateAccountRequest(BaseModel):
    """Partial update: only the fields present in the body change; null clears a field."""

    name: str | None = Field(default=None, max_length=_TEXT_LIMIT)
    type: AccountType | None = None
    # Only while the account has no movements.
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    institution: str | None = Field(default=None, max_length=_TEXT_LIMIT)
    icon: str | None = Field(default=None, max_length=_TEXT_LIMIT)
    color: str | None = Field(default=None, max_length=_TEXT_LIMIT)
    include_in_net_worth: bool | None = None
    sort_order: int | None = Field(default=None, ge=0, le=_MAX_SORT_ORDER)
    credit_limit: str | None = Field(default=None, max_length=_AMOUNT_LIMIT)
    statement_day: int | None = Field(default=None, ge=1, le=31)
    payment_due_day: int | None = Field(default=None, ge=1, le=31)
    # Replaces the whole list; [] removes every alias.
    aliases: Aliases | None = None

    @model_validator(mode="after")
    def _reject_null_for_required_fields(self) -> "UpdateAccountRequest":
        required = ("name", "type", "currency", "include_in_net_worth", "sort_order", "aliases")
        for field in required:
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self

    def changes(self) -> dict[str, Any]:
        return self.model_dump(exclude_unset=True)


# --- Dependencies ------------------------------------------------------------------------


def get_account_service(session: SessionDep, clock: ClockDep) -> AccountService:
    return AccountService(
        accounts=SqlAlchemyAccountRepository(session),
        usage=SqlAlchemyAccountUsage(session),
        opening_balances=build_transaction_service(session, clock),
        clock=clock,
        references=[
            FundAccountReferences(SqlAlchemyFundLinkRepository(session)),
            GoalAccountReferences(SqlAlchemyGoalRepository(session)),
            LoanAccountReferences(SqlAlchemyLoanRepository(session)),
            RecurrenceAccountReferences(SqlAlchemyRecurrenceRepository(session)),
        ],
    )


AccountServiceDep = Annotated[AccountService, Depends(get_account_service)]


# --- Routes ------------------------------------------------------------------------------


@router.get("", response_model=list[AccountResponse])
def list_accounts(
    principal: AccountsReader,
    accounts: AccountServiceDep,
    reports: ReportServiceDep,
    include_archived: bool = False,
) -> list[AccountResponse]:
    found = accounts.list_accounts(principal.user_id, include_archived=include_archived)
    return _present(reports, principal.user_id, found)


@router.post("", response_model=AccountResponse, status_code=status.HTTP_201_CREATED)
def create_account(
    payload: CreateAccountRequest,
    principal: SessionPrincipal,
    accounts: AccountServiceDep,
    reports: ReportServiceDep,
) -> AccountResponse:
    fields = payload.model_dump(exclude={"opening_balance"})
    account = accounts.create_account(
        principal.user_id, AccountInput(**fields), opening_balance=payload.opening_balance
    )
    return _present(reports, principal.user_id, [account])[0]


@router.get("/{account_id}", response_model=AccountResponse)
def read_account(
    account_id: ResourceId,
    principal: AccountsReader,
    accounts: AccountServiceDep,
    reports: ReportServiceDep,
) -> AccountResponse:
    account = accounts.get_account(principal.user_id, account_id)
    return _present(reports, principal.user_id, [account])[0]


@router.patch("/{account_id}", response_model=AccountResponse)
def update_account(
    account_id: ResourceId,
    payload: UpdateAccountRequest,
    principal: SessionPrincipal,
    accounts: AccountServiceDep,
    reports: ReportServiceDep,
) -> AccountResponse:
    account = accounts.update_account(principal.user_id, account_id, payload.changes())
    return _present(reports, principal.user_id, [account])[0]


@router.post("/{account_id}/archive", response_model=AccountResponse)
def archive_account(
    account_id: ResourceId,
    principal: SessionPrincipal,
    accounts: AccountServiceDep,
    reports: ReportServiceDep,
) -> AccountResponse:
    account = accounts.archive_account(principal.user_id, account_id)
    return _present(reports, principal.user_id, [account])[0]


@router.post("/{account_id}/unarchive", response_model=AccountResponse)
def unarchive_account(
    account_id: ResourceId,
    principal: SessionPrincipal,
    accounts: AccountServiceDep,
    reports: ReportServiceDep,
) -> AccountResponse:
    account = accounts.unarchive_account(principal.user_id, account_id)
    return _present(reports, principal.user_id, [account])[0]


@router.delete("/{account_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_account(
    account_id: ResourceId, principal: SessionPrincipal, accounts: AccountServiceDep
) -> Response:
    accounts.delete_account(principal.user_id, account_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
