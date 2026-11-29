"""Account use cases. Every operation is scoped to the calling user."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from app.accounts.domain import (
    MAX_ALIAS_LENGTH,
    MAX_ALIASES,
    MAX_COLOR_LENGTH,
    MAX_ICON_LENGTH,
    MAX_INSTITUTION_LENGTH,
    MAX_NAME_LENGTH,
    MIN_NUMERIC_ALIAS_LENGTH,
    Account,
    AccountReferences,
    AccountRepository,
    AccountType,
    AccountUsage,
    AccountValues,
    OpeningBalanceRecorder,
    normalize_alias,
)
from app.core.clock import Clock
from app.core.errors import ConflictError, DomainValidationError, NotFoundError
from app.currencies.domain import Money, get_currency

ACCOUNT_NOT_FOUND_MESSAGE = "Account not found"
DUPLICATE_NAME_MESSAGE = "An account with this name already exists"
MAX_DAY_OF_MONTH = 31


@dataclass(frozen=True, slots=True)
class AccountInput:
    """Account attributes as clients send them (the credit limit as a decimal string)."""

    name: str
    type: AccountType
    currency: str
    institution: str | None = None
    icon: str | None = None
    color: str | None = None
    include_in_net_worth: bool = True
    sort_order: int = 0
    credit_limit: str | None = None
    statement_day: int | None = None
    payment_due_day: int | None = None
    # Free text; stored normalized (see normalize_alias).
    aliases: Sequence[str] = ()


def _aliases(values: Sequence[str]) -> tuple[str, ...]:
    """Normalized, de-duplicated aliases in the given order."""
    aliases: dict[str, None] = {}
    for value in values:
        alias = normalize_alias(value)
        if not alias:
            continue
        if len(alias) > MAX_ALIAS_LENGTH:
            raise DomainValidationError(f"Aliases must be at most {MAX_ALIAS_LENGTH} characters")
        if alias.isdigit() and len(alias) < MIN_NUMERIC_ALIAS_LENGTH:
            raise DomainValidationError(
                f"A numeric alias needs at least {MIN_NUMERIC_ALIAS_LENGTH} digits, "
                "or it would be read as an amount"
            )
        aliases[alias] = None
    if len(aliases) > MAX_ALIASES:
        raise DomainValidationError(f"An account can have at most {MAX_ALIASES} aliases")
    return tuple(aliases)


def _optional_text(value: str | None, field: str, max_length: int) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if len(value) > max_length:
        raise DomainValidationError(f"{field} must be at most {max_length} characters")
    return value or None


def _validate(data: AccountInput) -> AccountValues:
    name = data.name.strip()
    if not name or len(name) > MAX_NAME_LENGTH:
        raise DomainValidationError(f"Name must be between 1 and {MAX_NAME_LENGTH} characters")
    currency = get_currency(data.currency)

    card_fields = (data.credit_limit, data.statement_day, data.payment_due_day)
    if data.type is not AccountType.CREDIT_CARD and any(v is not None for v in card_fields):
        raise DomainValidationError(
            "credit_limit, statement_day and payment_due_day are only allowed on "
            "credit_card accounts"
        )
    credit_limit = None
    if data.credit_limit is not None:
        credit_limit = Money.parse(data.credit_limit, currency).amount
        if credit_limit <= 0:
            raise DomainValidationError("credit_limit must be greater than zero")
    for field, day in (
        ("statement_day", data.statement_day),
        ("payment_due_day", data.payment_due_day),
    ):
        if day is not None and not 1 <= day <= MAX_DAY_OF_MONTH:
            raise DomainValidationError(f"{field} must be between 1 and {MAX_DAY_OF_MONTH}")
    if data.sort_order < 0:
        raise DomainValidationError("sort_order must not be negative")

    return AccountValues(
        name=name,
        type=data.type,
        currency=currency.code,
        institution=_optional_text(data.institution, "institution", MAX_INSTITUTION_LENGTH),
        icon=_optional_text(data.icon, "icon", MAX_ICON_LENGTH),
        color=_optional_text(data.color, "color", MAX_COLOR_LENGTH),
        include_in_net_worth=data.include_in_net_worth,
        sort_order=data.sort_order,
        credit_limit=credit_limit,
        statement_day=data.statement_day,
        payment_due_day=data.payment_due_day,
        aliases=_aliases(data.aliases),
    )


def _input_from(account: Account) -> AccountInput:
    credit_limit = (
        Money(account.credit_limit, get_currency(account.currency)).to_decimal_string()
        if account.credit_limit is not None
        else None
    )
    return AccountInput(
        name=account.name,
        type=account.type,
        currency=account.currency,
        institution=account.institution,
        icon=account.icon,
        color=account.color,
        include_in_net_worth=account.include_in_net_worth,
        sort_order=account.sort_order,
        credit_limit=credit_limit,
        statement_day=account.statement_day,
        payment_due_day=account.payment_due_day,
        aliases=account.aliases,
    )


class AccountService:
    def __init__(
        self,
        *,
        accounts: AccountRepository,
        usage: AccountUsage,
        opening_balances: OpeningBalanceRecorder,
        clock: Clock,
        references: Sequence[AccountReferences] = (),
    ) -> None:
        self._accounts = accounts
        self._usage = usage
        self._opening_balances = opening_balances
        self._clock = clock
        # Planning records that point at accounts: they block deletes.
        self._references = references

    def list_accounts(self, user_id: int, *, include_archived: bool = False) -> list[Account]:
        return self._accounts.list(user_id, include_archived=include_archived)

    def get_account(self, user_id: int, account_id: int) -> Account:
        account = self._accounts.get(user_id, account_id)
        if account is None:
            raise NotFoundError(ACCOUNT_NOT_FOUND_MESSAGE)
        return account

    def create_account(
        self, user_id: int, data: AccountInput, *, opening_balance: str | None = None
    ) -> Account:
        """Create an account. A non-zero ``opening_balance`` (signed, in the account currency)
        is recorded as an adjustment dated today."""
        values = _validate(data)
        initial = None
        if opening_balance is not None:
            initial = Money.parse(opening_balance, get_currency(values.currency))
        if self._accounts.name_taken(user_id, values.name):
            raise ConflictError(DUPLICATE_NAME_MESSAGE)
        self._check_aliases_free(user_id, values.aliases)
        account = self._accounts.add(user_id=user_id, values=values, now=self._clock.now())
        if initial is not None and initial.amount != 0:
            self._opening_balances.record_opening_balance(user_id, account.id, initial)
        return account

    def update_account(self, user_id: int, account_id: int, changes: Mapping[str, Any]) -> Account:
        """Apply a partial update. ``changes`` maps AccountInput field names to new values."""
        account = self.get_account(user_id, account_id)
        values = _validate(replace(_input_from(account), **changes))
        if values.currency != account.currency and self._usage.has_movements(account.id):
            raise ConflictError("The currency of an account with movements cannot be changed")
        if self._accounts.name_taken(user_id, values.name, exclude_id=account.id):
            raise ConflictError(DUPLICATE_NAME_MESSAGE)
        self._check_aliases_free(user_id, values.aliases, exclude_id=account.id)
        return self._accounts.update(account.id, values=values, now=self._clock.now())

    def archive_account(self, user_id: int, account_id: int) -> Account:
        """Archived accounts keep their history but accept no new movements."""
        return self._set_archived(user_id, account_id, archived=True)

    def unarchive_account(self, user_id: int, account_id: int) -> Account:
        return self._set_archived(user_id, account_id, archived=False)

    def delete_account(self, user_id: int, account_id: int) -> None:
        account = self.get_account(user_id, account_id)
        if self._usage.has_movements(account.id):
            raise ConflictError("An account with movements cannot be deleted; archive it instead")
        for references in self._references:
            use = references.describe_use(account.id)
            if use is not None:
                raise ConflictError(
                    f"An account used by {use} cannot be deleted; archive it instead"
                )
        self._accounts.delete(account.id)

    def _check_aliases_free(
        self, user_id: int, aliases: Sequence[str], *, exclude_id: int | None = None
    ) -> None:
        """An alias must point to one account only (archived ones included, so unarchiving
        never creates a clash)."""
        if not aliases:
            return
        for other in self._accounts.list(user_id, include_archived=True):
            taken = set(aliases) & set(other.aliases)
            if other.id != exclude_id and taken:
                raise ConflictError(
                    f"Alias {min(taken)!r} is already used by account {other.name!r}"
                )

    def _set_archived(self, user_id: int, account_id: int, *, archived: bool) -> Account:
        account = self.get_account(user_id, account_id)
        if account.is_archived == archived:
            return account
        return self._accounts.set_archived(account.id, archived=archived, now=self._clock.now())
