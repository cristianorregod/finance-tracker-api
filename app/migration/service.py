"""Migration use case: rebuild the legacy data in the new ledger through the domain services.

Every movement is created with ``TransactionService`` (``source=migration``, ``source_ref`` =
legacy id), so the ledger rules apply exactly as in the API. Records whose ``source_ref``
already exists are skipped, which makes a re-run a no-op.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, localcontext
from enum import StrEnum
from typing import Protocol

from app.accounts.domain import Account, normalize_name
from app.accounts.service import AccountInput, AccountService
from app.categories.domain import Category
from app.core.clock import Clock, is_valid_timezone
from app.currencies.domain import (
    DEFAULT_BASE_CURRENCY,
    Currency,
    ExchangeRateMissingError,
    Money,
    get_currency,
)
from app.currencies.service import ExchangeRateService
from app.identity.domain import Role, User, UserProvisioner, UserRepository
from app.identity.service import normalize_email
from app.migration.config import MigrationConfig
from app.migration.errors import MigrationError
from app.migration.legacy import LegacyData, LegacyTransaction
from app.migration.rules import (
    LEGACY_CURRENCY,
    AccountSpec,
    CategoryTree,
    Issue,
    Plan,
    RuleContext,
    classify,
    first_rate_day,
    resolve_accounts,
)
from app.transactions.domain import (
    MAX_DESCRIPTION_LENGTH,
    MAX_NOTES_LENGTH,
    TransactionKind,
    TransactionSource,
)
from app.transactions.service import TransactionInput, TransactionService

# Synchronizes the official rates of a date range; returns a one-line summary.
RateSync = Callable[[date, date], str]

# Rates are synced from a few days before the first foreign-currency movement, so the
# "rate on or before" lookup always finds one.
RATE_LOOKBACK_DAYS = 7
UNTITLED_DESCRIPTION = "(sin título)"


class CategoryLister(Protocol):
    def list_for_user(self, user_id: int) -> list[Category]: ...


class MigrationLedger(Protocol):
    def source_refs(self, user_id: int) -> set[str]:
        """``source_ref`` of every migrated transaction of the user."""
        ...


class Status(StrEnum):
    CREATED = "created"
    EXISTING = "existing"
    EXCLUDED = "excluded"


@dataclass(frozen=True, slots=True)
class Conversion:
    """A legacy COP amount converted to a foreign-currency account."""

    on: date
    cop: Money
    rate: Decimal
    converted: Money


@dataclass(frozen=True, slots=True)
class RecordOutcome:
    plan: Plan
    status: Status
    issues: tuple[Issue, ...]
    conversion: Conversion | None = None


@dataclass(frozen=True, slots=True)
class AccountOutcome:
    spec: AccountSpec
    account: Account
    created: bool


@dataclass(frozen=True, slots=True)
class MigrationResult:
    cutoff: date
    user_created: bool
    accounts: tuple[AccountOutcome, ...]
    records: tuple[RecordOutcome, ...]
    # Summary of the rate sync, None when no account uses a foreign currency.
    rates: str | None
    skipped_tables: Mapping[str, int]

    def count(self, status: Status) -> int:
        return sum(1 for record in self.records if record.status is status)


def convert_from_cop(cop: Money, rate: Decimal, target: Currency) -> Money:
    """``cop / rate`` (rates are COP per unit of ``target``), rounded half up to cents."""
    with localcontext() as context:
        context.prec = 60
        scale = Decimal(10) ** (target.exponent - cop.currency.exponent)
        value = Decimal(cop.amount) / rate * scale
        return Money(int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP)), target)


def _description(record: LegacyTransaction) -> str:
    return record.title.strip()[:MAX_DESCRIPTION_LENGTH] or UNTITLED_DESCRIPTION


def _notes(record: LegacyTransaction) -> str | None:
    return (record.description or "").strip()[:MAX_NOTES_LENGTH] or None


class MigrationService:
    def __init__(
        self,
        *,
        users: UserRepository,
        provisioner: UserProvisioner,
        categories: CategoryLister,
        accounts: AccountService,
        transactions: TransactionService,
        rates: ExchangeRateService,
        ledger: MigrationLedger,
        sync_rates: RateSync,
        clock: Clock,
        default_timezone: str,
    ) -> None:
        self._users = users
        self._provisioner = provisioner
        self._categories = categories
        self._accounts = accounts
        self._transactions = transactions
        self._rates = rates
        self._ledger = ledger
        self._sync_rates = sync_rates
        self._clock = clock
        self._default_timezone = default_timezone

    def run(self, legacy: LegacyData, config: MigrationConfig) -> MigrationResult:
        specs = resolve_accounts(legacy, config)
        user, user_created = self._user(legacy, config)
        tree = CategoryTree(self._categories.list_for_user(user.id))
        tree.check(config)
        accounts = self._accounts_for(user.id, specs)
        by_key = {outcome.spec.key: outcome.account for outcome in accounts}

        context = RuleContext(
            config=config,
            account_keys={s.legacy_id: s.key for s in specs if s.legacy_id is not None},
            account_types={spec.key: spec.type for spec in specs},
            legacy_categories=legacy.categories,
            kind_of=tree.kind_of,
        )
        plans = [classify(record, context) for record in legacy.transactions]

        rates = None
        foreign = {spec.key for spec in specs if spec.currency != LEGACY_CURRENCY}
        if foreign:
            first_day = first_rate_day(plans, foreign, config.cutoff_date)
            start = first_day - timedelta(days=RATE_LOOKBACK_DAYS)
            rates = self._sync_rates(start, config.cutoff_date)

        existing = self._ledger.source_refs(user.id)
        records = tuple(self._import(user.id, plan, by_key, tree, existing) for plan in plans)
        return MigrationResult(
            cutoff=config.cutoff_date,
            user_created=user_created,
            accounts=tuple(accounts),
            records=records,
            rates=rates,
            skipped_tables=dict(legacy.skipped_tables),
        )

    # --- User and accounts ---------------------------------------------------------------

    def _user(self, legacy: LegacyData, config: MigrationConfig) -> tuple[User, bool]:
        """The legacy user in the target database, created (with the default categories and
        the bcrypt hash as-is) when missing."""
        if len(legacy.users) != 1:
            raise MigrationError(f"Expected one legacy user, found {len(legacy.users)}")
        (source,) = legacy.users
        email = normalize_email(source.email)
        existing = self._users.get_by_email(email)
        if existing is not None:
            return existing, False
        try:
            role = Role(source.role.strip().upper())
        except ValueError as exc:
            raise MigrationError(f"Unknown legacy role {source.role!r}") from exc
        if not source.password_hash.startswith("$2"):
            raise MigrationError("The legacy password is not a bcrypt hash")
        timezone = config.user.timezone or self._default_timezone
        if not is_valid_timezone(timezone):
            raise MigrationError(f"Timezone {timezone!r} is not a valid IANA timezone")
        user = self._users.add(
            email=email,
            name=source.name.strip() or email,
            password_hash=source.password_hash,
            role=role,
            timezone=timezone,
            base_currency=DEFAULT_BASE_CURRENCY.code,
            now=self._clock.now(),
        )
        self._provisioner.provision(user.id)
        return user, True

    def _accounts_for(self, user_id: int, specs: Iterable[AccountSpec]) -> list[AccountOutcome]:
        """Reuse the accounts that already exist (matched by name), create the others."""
        existing = {
            normalize_name(account.name): account
            for account in self._accounts.list_accounts(user_id, include_archived=True)
        }
        outcomes = []
        for spec in specs:
            found = existing.get(normalize_name(spec.name))
            if found is not None:
                if found.type is not spec.type or found.currency != spec.currency.code:
                    raise MigrationError(
                        f"Account {spec.key!r} already exists with another type or currency"
                    )
                outcomes.append(AccountOutcome(spec=spec, account=found, created=False))
                continue
            account = self._accounts.create_account(
                user_id,
                AccountInput(
                    name=spec.name,
                    type=spec.type,
                    currency=spec.currency.code,
                    institution=spec.institution,
                    include_in_net_worth=spec.include_in_net_worth,
                    sort_order=spec.sort_order,
                    credit_limit=spec.credit_limit,
                    statement_day=spec.statement_day,
                    payment_due_day=spec.payment_due_day,
                ),
            )
            outcomes.append(AccountOutcome(spec=spec, account=account, created=True))
        return outcomes

    # --- Movements -----------------------------------------------------------------------

    def _import(
        self,
        user_id: int,
        plan: Plan,
        accounts: Mapping[str, Account],
        tree: CategoryTree,
        existing: set[str],
    ) -> RecordOutcome:
        if plan.excluded:
            return RecordOutcome(plan=plan, status=Status.EXCLUDED, issues=plan.issues)
        data, conversion = self._input(plan, accounts, tree)
        if data is None:
            issues = (*plan.issues, Issue.ZERO_AFTER_CONVERSION)
            return RecordOutcome(
                plan=plan, status=Status.EXCLUDED, issues=issues, conversion=conversion
            )
        if data.source_ref in existing:
            return RecordOutcome(
                plan=plan, status=Status.EXISTING, issues=plan.issues, conversion=conversion
            )
        self._transactions.create_transaction(user_id, data, source=TransactionSource.MIGRATION)
        return RecordOutcome(
            plan=plan, status=Status.CREATED, issues=plan.issues, conversion=conversion
        )

    def _input(
        self, plan: Plan, accounts: Mapping[str, Account], tree: CategoryTree
    ) -> tuple[TransactionInput | None, Conversion | None]:
        """The service input for a plan, or None when a converted amount rounds to zero."""
        record = plan.record
        assert plan.kind is not None and record.occurred_on is not None
        on = record.occurred_on
        cop = Money(plan.amount, LEGACY_CURRENCY)
        common = {
            "kind": plan.kind,
            "description": _description(record),
            "occurred_on": on,
            "notes": _notes(record),
            "source_ref": str(record.id),
        }
        if plan.kind is TransactionKind.TRANSFER:
            assert plan.from_account is not None and plan.to_account is not None
            source, target = accounts[plan.from_account], accounts[plan.to_account]
            amount, outgoing = self._in_currency(cop, source.currency, on)
            to_amount, incoming = self._in_currency(cop, target.currency, on)
            conversion = outgoing or incoming
            if amount.amount == 0 or to_amount.amount == 0:
                return None, conversion
            return TransactionInput(
                **common,
                amount=amount.to_decimal_string(),
                from_account_id=source.id,
                to_account_id=target.id,
                to_amount=(
                    to_amount.to_decimal_string() if target.currency != source.currency else None
                ),
            ), conversion

        assert plan.account is not None
        account = accounts[plan.account]
        money, conversion = self._in_currency(cop, account.currency, on)
        if money.amount == 0:
            return None, conversion
        category_id = None
        if plan.category is not None:
            category = tree.find(plan.category)
            assert category is not None  # checked before importing
            category_id = category.id
        return TransactionInput(
            **common,
            # Positive, except for adjustments (signed).
            amount=money.to_decimal_string(),
            account_id=account.id,
            category_id=category_id,
        ), conversion

    def _in_currency(self, cop: Money, code: str, on: date) -> tuple[Money, Conversion | None]:
        currency = get_currency(code)
        if currency == LEGACY_CURRENCY:
            return cop, None
        rate = self._rates.find_rate(currency.code, on)
        if rate is None:
            raise ExchangeRateMissingError(
                f"No {currency.code} rate on or before {on.isoformat()} to convert a legacy "
                "COP amount"
            )
        converted = convert_from_cop(cop, rate.rate, currency)
        return converted, Conversion(on=on, cop=cop, rate=rate.rate, converted=converted)
