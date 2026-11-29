"""Migration use case: rebuild the legacy data in the new ledger through the domain services.

Every movement is created with ``TransactionService`` (``source=migration``, ``source_ref`` =
legacy id), so the ledger rules apply exactly as in the API. Records whose ``source_ref``
already exists are skipped, which makes a re-run a no-op. Finally, one adjustment per account
on the cutoff date makes every computed balance equal the real one from the settings.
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
from app.core.errors import DomainError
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
    LegacyOpening,
    Plan,
    RuleContext,
    accounts_with_movements,
    classify,
    first_rate_day,
    legacy_openings,
    resolve_accounts,
)
from app.reports.domain import NetWorth
from app.reports.service import ReportService
from app.transactions.domain import (
    MAX_DESCRIPTION_LENGTH,
    MAX_NOTES_LENGTH,
    OPENING_BALANCE_DESCRIPTION,
    Transaction,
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
RECONCILIATION_DESCRIPTION = "Ajuste de conciliación"


class CategoryLister(Protocol):
    def list_for_user(self, user_id: int) -> list[Category]: ...


class MigrationLedger(Protocol):
    def source_refs(self, user_id: int) -> set[str]:
        """``source_ref`` of every migrated transaction of the user."""
        ...

    def find_id(self, user_id: int, source_ref: str) -> int | None:
        """Id of the migrated transaction with this ``source_ref``, if any."""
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
class OpeningOutcome:
    opening: LegacyOpening
    status: Status
    conversion: Conversion | None = None


@dataclass(frozen=True, slots=True)
class AccountOutcome:
    spec: AccountSpec
    account: Account
    created: bool


class AdjustmentAction(StrEnum):
    CREATED = "created"
    UPDATED = "updated"
    UNCHANGED = "unchanged"
    REMOVED = "removed"
    NOT_NEEDED = "not_needed"


@dataclass(frozen=True, slots=True)
class Reconciliation:
    """How an account's computed balance was brought to its real balance."""

    outcome: AccountOutcome
    # Balance of the migrated movements, without the adjustment.
    computed: Money
    real: Money
    # Balance after the adjustment (always equal to `real`).
    final: Money
    action: AdjustmentAction
    archived: bool
    # "Saldo inicial" or "Ajuste de conciliación" (see `adjustment_description`).
    description: str

    @property
    def adjustment(self) -> Money:
        return self.real - self.computed


@dataclass(frozen=True, slots=True)
class MigrationResult:
    cutoff: date
    user_created: bool
    accounts: tuple[AccountOutcome, ...]
    # Initial balances of legacy accounts.
    openings: tuple[OpeningOutcome, ...]
    records: tuple[RecordOutcome, ...]
    reconciliations: tuple[Reconciliation, ...]
    # None when it could not be computed; `net_worth_error` then says why.
    net_worth: NetWorth | None
    net_worth_error: str | None
    # Summary of the rate sync, None when no account uses a foreign currency.
    rates: str | None
    skipped_tables: Mapping[str, int]

    def count(self, status: Status) -> int:
        return sum(1 for record in self.records if record.status is status)

    @property
    def adjustments(self) -> int:
        return sum(1 for item in self.reconciliations if item.adjustment.amount != 0)


def reconciliation_ref(account_id: int) -> str:
    return f"reconcile:{account_id}"


def opening_ref(legacy_account_id: int) -> str:
    return f"opening:{legacy_account_id}"


def adjustment_description(spec: AccountSpec, *, has_history: bool) -> str:
    """A new account without migrated movements starts with a "Saldo inicial". Every other
    account (legacy, or new but receiving legacy records through rules or overrides) gets a
    reconciliation of its history."""
    if spec.is_new and not has_history:
        return OPENING_BALANCE_DESCRIPTION
    return RECONCILIATION_DESCRIPTION


class _ArchivedAccounts:
    """Archived accounts accept no new movements: the migration reopens the ones it has to
    write to and archives them again at the end."""

    def __init__(self, service: AccountService, user_id: int, accounts: Iterable[Account]) -> None:
        self._service = service
        self._user_id = user_id
        self.archived = {account.id for account in accounts if account.is_archived}
        self.reopened: set[int] = set()

    def reopen(self, account_ids: Iterable[int | None]) -> None:
        for account_id in account_ids:
            if account_id is not None and account_id in self.archived:
                self._service.unarchive_account(self._user_id, account_id)
                self.archived.discard(account_id)
                self.reopened.add(account_id)

    def archive(self, account_ids: Iterable[int]) -> None:
        for account_id in {*account_ids, *self.reopened}:
            if account_id not in self.archived:
                self._service.archive_account(self._user_id, account_id)
                self.archived.add(account_id)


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
        reports: ReportService,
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
        self._reports = reports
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
        archived = _ArchivedAccounts(self._accounts, user.id, by_key.values())

        context = RuleContext(
            config=config,
            account_keys={s.legacy_id: s.key for s in specs if s.legacy_id is not None},
            account_types={spec.key: spec.type for spec in specs},
            legacy_categories=legacy.categories,
            kind_of=tree.kind_of,
        )
        plans = [classify(record, context) for record in legacy.transactions]
        openings = legacy_openings(legacy, specs, plans, config.cutoff_date)

        rates = None
        foreign = {spec.key for spec in specs if spec.currency != LEGACY_CURRENCY}
        if foreign:
            first_day = first_rate_day(plans, openings, foreign, config.cutoff_date)
            start = first_day - timedelta(days=RATE_LOOKBACK_DAYS)
            rates = self._sync_rates(start, config.cutoff_date)

        existing = self._ledger.source_refs(user.id)
        opening_outcomes = tuple(
            self._import_opening(user.id, opening, by_key, existing, archived)
            for opening in openings
        )
        records = tuple(
            self._import(user.id, plan, by_key, tree, existing, archived) for plan in plans
        )
        reconciliations = self._reconcile(
            user.id, accounts, config.cutoff_date, archived, accounts_with_movements(plans)
        )
        net_worth, net_worth_error = None, None
        try:
            net_worth = self._reports.net_worth(user.id)
        except DomainError as exc:
            net_worth_error = exc.message
        return MigrationResult(
            cutoff=config.cutoff_date,
            user_created=user_created,
            accounts=tuple(accounts),
            openings=opening_outcomes,
            records=records,
            reconciliations=reconciliations,
            net_worth=net_worth,
            net_worth_error=net_worth_error,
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
        archived: _ArchivedAccounts,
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
        archived.reopen((data.account_id, data.from_account_id, data.to_account_id))
        self._transactions.create_transaction(user_id, data, source=TransactionSource.MIGRATION)
        return RecordOutcome(
            plan=plan, status=Status.CREATED, issues=plan.issues, conversion=conversion
        )

    def _import_opening(
        self,
        user_id: int,
        opening: LegacyOpening,
        accounts: Mapping[str, Account],
        existing: set[str],
        archived: _ArchivedAccounts,
    ) -> OpeningOutcome:
        """A legacy initial balance becomes a "Saldo inicial" adjustment on its date."""
        assert opening.spec.legacy_id is not None
        account = accounts[opening.spec.key]
        cop = Money(opening.amount, LEGACY_CURRENCY)
        money, conversion = self._in_currency(cop, account.currency, opening.on)
        ref = opening_ref(opening.spec.legacy_id)
        if money.amount == 0:
            return OpeningOutcome(opening=opening, status=Status.EXCLUDED, conversion=conversion)
        if ref in existing:
            return OpeningOutcome(opening=opening, status=Status.EXISTING, conversion=conversion)
        archived.reopen([account.id])
        self._transactions.create_transaction(
            user_id,
            TransactionInput(
                kind=TransactionKind.ADJUSTMENT,
                amount=money.to_decimal_string(),
                description=OPENING_BALANCE_DESCRIPTION,
                occurred_on=opening.on,
                account_id=account.id,
                source_ref=ref,
            ),
            source=TransactionSource.MIGRATION,
        )
        return OpeningOutcome(opening=opening, status=Status.CREATED, conversion=conversion)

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

    # --- Reconciliation -------------------------------------------------------------------

    def _reconcile(
        self,
        user_id: int,
        accounts: Iterable[AccountOutcome],
        cutoff: date,
        archived: _ArchivedAccounts,
        with_history: set[str],
    ) -> tuple[Reconciliation, ...]:
        """One adjustment per account on the cutoff date so its balance equals the real one.

        The adjustment is identified by account (``reconcile:<id>``) and recomputed on every
        run: it is created, updated or removed as the history or the real balance change.
        """
        outcomes = list(accounts)
        balances = self._reports.account_balances(user_id, [o.account for o in outcomes])
        actions = []
        for outcome in outcomes:
            account = outcome.account
            existing = self._adjustment(user_id, account.id)
            current = existing.entries[0].amount if existing is not None else 0
            computed = balances[account.id].balance - Money(current, outcome.spec.currency)
            needed = outcome.spec.real_balance - computed
            description = adjustment_description(
                outcome.spec, has_history=outcome.spec.key in with_history
            )
            action = self._apply_adjustment(
                user_id, account.id, existing, needed, cutoff, description, archived
            )
            actions.append((outcome, computed, action, description))

        final = self._reports.account_balances(user_id, [o.account for o in outcomes])
        mismatched = [
            o.spec.key for o in outcomes if final[o.account.id].balance != o.spec.real_balance
        ]
        if mismatched:
            raise MigrationError(f"Balances still differ after reconciling: {mismatched}")
        archived.archive(o.account.id for o in outcomes if o.spec.archive)
        return tuple(
            Reconciliation(
                outcome=outcome,
                computed=computed,
                real=outcome.spec.real_balance,
                final=final[outcome.account.id].balance,
                action=action,
                archived=outcome.account.id in archived.archived,
                description=description,
            )
            for outcome, computed, action, description in actions
        )

    def _adjustment(self, user_id: int, account_id: int) -> Transaction | None:
        transaction_id = self._ledger.find_id(user_id, reconciliation_ref(account_id))
        if transaction_id is None:
            return None
        return self._transactions.get_transaction(user_id, transaction_id)

    def _apply_adjustment(
        self,
        user_id: int,
        account_id: int,
        existing: Transaction | None,
        needed: Money,
        cutoff: date,
        description: str,
        archived: _ArchivedAccounts,
    ) -> AdjustmentAction:
        if needed.amount == 0:
            if existing is None:
                return AdjustmentAction.NOT_NEEDED
            self._transactions.delete_transaction(user_id, existing.id)
            return AdjustmentAction.REMOVED
        if existing is None:
            archived.reopen([account_id])
            self._transactions.create_transaction(
                user_id,
                TransactionInput(
                    kind=TransactionKind.ADJUSTMENT,
                    amount=needed.to_decimal_string(),
                    description=description,
                    occurred_on=cutoff,
                    account_id=account_id,
                    source_ref=reconciliation_ref(account_id),
                ),
                source=TransactionSource.MIGRATION,
            )
            return AdjustmentAction.CREATED
        unchanged = (
            existing.entries[0].amount == needed.amount
            and existing.occurred_on == cutoff
            and existing.description == description
        )
        if unchanged:
            return AdjustmentAction.UNCHANGED
        self._transactions.update_transaction(
            user_id,
            existing.id,
            {
                "amount": needed.to_decimal_string(),
                "occurred_on": cutoff,
                "description": description,
            },
        )
        return AdjustmentAction.UPDATED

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
