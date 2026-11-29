"""Pure mapping rules: how legacy accounts and records become ledger accounts and movements.

Only generic rules live here. Everything personal (account names, balances, keywords tied to
people, funds or specific loans, per-record decisions) comes from the settings file.
"""

import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal
from enum import StrEnum
from typing import NamedTuple

from app.accounts.domain import AccountType
from app.categories.domain import Category, CategoryKind, normalize_name
from app.core.errors import DomainValidationError
from app.currencies.domain import COP, Currency, Money, get_currency
from app.migration.config import KeywordRule, MigrationConfig, Override, OverrideKind
from app.migration.errors import ConfigError
from app.migration.legacy import LegacyData, LegacyTransaction
from app.transactions.domain import TransactionKind

# Every legacy amount is in COP, whatever the currency of the new account.
LEGACY_CURRENCY = COP

LEGACY_TYPES = ("INCOME", "EXPENSE", "TRANSFER", "SAVING")

# Keyed by normalized legacy `account_type`.
LEGACY_ACCOUNT_TYPES: dict[str, AccountType] = {
    "ahorros": AccountType.SAVINGS,
    "tarjeta de credito": AccountType.CREDIT_CARD,
    "billetera digital": AccountType.DIGITAL_WALLET,
    "efectivo": AccountType.CASH,
    "inversiones": AccountType.INVESTMENT,
}

# Legacy category name -> new category path. Ambiguous legacy categories map to a group.
LEGACY_CATEGORY_MAP: dict[str, str] = {
    "Earnings": "Ingresos",
    "Groceries": "Alimentación > Mercado",
    "Dining Out": "Alimentación > Restaurantes",
    "Transportation": "Transporte",
    "Housing": "Vivienda",
    "Utilities": "Vivienda > Servicios públicos",
    "Healthcare": "Salud",
    "Education": "Educación",
    "Childcare": "Familia e hijos > Cuidado",
    "Personal Care": "Personal > Cuidado personal",
    "Fitness": "Personal > Gimnasio",
    "Clothing": "Personal > Ropa",
    "Subscriptions": "Entretenimiento > Suscripciones",
    "Entertainment": "Entretenimiento > Salidas",
    "Travel": "Entretenimiento > Viajes",
    "Hobbies": "Entretenimiento > Hobbies",
    "Gifts": "Regalos y donaciones",
}


def _rule(keywords: tuple[str, ...], category: str) -> KeywordRule:
    return KeywordRule(keywords=keywords, category=category)


# Debt payments: financial costs first, so "cuota de manejo" is not taken for a loan.
FINANCIAL_COST_RULES: tuple[KeywordRule, ...] = (
    _rule(("interes",), "Costos financieros > Intereses"),
    _rule(
        ("deudor", "seguro de vida", "seguro tc", "seguro de tc", "seguro tarjeta"),
        "Costos financieros > Seguros deudores",
    ),
    _rule(("manejo",), "Costos financieros > Cuota de manejo"),
    _rule(("4x1000", "4 x 1000", "gmf"), "Costos financieros > 4x1000"),
    _rule(("comision",), "Costos financieros > Comisiones"),
)
LOAN_KEYWORDS: tuple[str, ...] = ("cuota", "abono", "credito", "prestamo")


def normalize_text(value: str) -> str:
    """Lowercase, accent-free, single-spaced text for keyword matching."""
    decomposed = unicodedata.normalize("NFKD", value)
    stripped = "".join(char for char in decomposed if not unicodedata.combining(char))
    return " ".join(stripped.casefold().split())


def matching_keyword(keywords: Iterable[str], title: str) -> str | None:
    text = normalize_text(title)
    return next((k for k in keywords if normalize_text(k) in text), None)


def first_match(rules: Iterable[KeywordRule], title: str) -> tuple[KeywordRule, str] | None:
    """The first rule with a keyword contained in ``title``, and that keyword."""
    for rule in rules:
        keyword = matching_keyword(rule.keywords, title)
        if keyword is not None:
            return rule, keyword
    return None


def to_minor_units(amount: float) -> tuple[int, bool]:
    """COP minor units (cents) of a legacy float, and whether it was a whole peso."""
    value = Decimal(repr(amount))
    exact = value == value.to_integral_value()
    minor = (value * 10**LEGACY_CURRENCY.exponent).quantize(Decimal(1), rounding=ROUND_HALF_EVEN)
    return int(minor), exact


# --- Accounts --------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AccountSpec:
    """A target account resolved from the settings and the legacy database."""

    key: str
    legacy_id: int | None
    name: str
    type: AccountType
    currency: Currency
    # Signed real balance at the cutoff date (a credit card's is -debt).
    real_balance: Money
    credit_limit: str | None
    statement_day: int | None
    payment_due_day: int | None
    institution: str | None
    include_in_net_worth: bool
    archive: bool
    sort_order: int

    @property
    def is_new(self) -> bool:
        return self.legacy_id is None


def resolve_accounts(legacy: LegacyData, config: MigrationConfig) -> list[AccountSpec]:
    """Combine the settings with the legacy accounts. Raises ConfigError listing every
    problem found."""
    legacy_accounts = {account.id: account for account in legacy.accounts}
    problems: list[str] = []
    configured = {a.legacy_id for a in config.accounts if a.legacy_id is not None}
    missing = sorted(set(legacy_accounts) - configured)
    if missing:
        problems.append(f"legacy accounts missing from the config: {missing}")

    specs = []
    for order, item in enumerate(config.accounts):
        source = legacy_accounts.get(item.legacy_id) if item.legacy_id is not None else None
        if item.legacy_id is not None and source is None:
            problems.append(f"account {item.key!r}: legacy account {item.legacy_id} not found")
            continue
        account_type = item.type
        if account_type is None and source is not None:
            account_type = LEGACY_ACCOUNT_TYPES.get(normalize_text(source.account_type))
        if account_type is None:
            problems.append(f"account {item.key!r}: unknown legacy type, set `type`")
            continue
        is_card = account_type is AccountType.CREDIT_CARD
        if is_card != (item.debt is not None):
            problems.append(f"account {item.key!r}: credit cards use `debt`, others `balance`")
            continue
        try:
            currency = get_currency(item.currency)
            amount = Money.parse(item.debt if is_card else item.balance or "", currency)
        except DomainValidationError as exc:
            problems.append(f"account {item.key!r}: {exc.message}")
            continue
        real_balance = -amount if is_card else amount
        if item.archive and real_balance.amount != 0:
            problems.append(
                f"account {item.key!r}: only accounts with a zero balance can be archived"
            )
            continue
        name = item.name or (source.name if source is not None else item.key)
        specs.append(
            AccountSpec(
                key=item.key,
                legacy_id=item.legacy_id,
                name=name.strip(),
                type=account_type,
                currency=currency,
                real_balance=real_balance,
                credit_limit=item.credit_limit,
                statement_day=item.statement_day,
                payment_due_day=item.payment_due_day,
                institution=item.institution,
                include_in_net_worth=item.include_in_net_worth,
                archive=item.archive,
                sort_order=order,
            )
        )
    if problems:
        raise ConfigError("Invalid account settings:\n" + "\n".join(f"  - {p}" for p in problems))
    return specs


# --- Categories ------------------------------------------------------------------------------


class CategoryTree:
    """Resolves ``"Group > Category"`` (or ``"Group"``) paths against a user's categories."""

    def __init__(self, categories: Iterable[Category]) -> None:
        categories = list(categories)
        self._groups = {normalize_name(c.name): c for c in categories if c.is_group}
        self._children = {
            (c.parent_id, normalize_name(c.name)): c for c in categories if not c.is_group
        }

    def find(self, path: str) -> Category | None:
        parts = [part.strip() for part in path.split(">")]
        if not 1 <= len(parts) <= 2:
            return None
        group = self._groups.get(normalize_name(parts[0]))
        if group is None or len(parts) == 1:
            return group
        return self._children.get((group.id, normalize_name(parts[1])))

    def kind_of(self, path: str) -> CategoryKind | None:
        category = self.find(path)
        return category.kind if category is not None else None

    def check(self, config: MigrationConfig) -> None:
        """Every path used by the built-in rules and the settings must exist, with the kind
        each use requires. Raises ConfigError listing the problems."""
        expense_paths = {
            config.fallback_categories.expense,
            config.savings.fallback_category,
            config.debt_payments.loan_category,
            config.debt_payments.fallback_category,
            *(rule.category for rule in FINANCIAL_COST_RULES),
            *(r.category for r in config.savings.rules if r.category is not None),
            *(r.category for r in config.debt_payments.financial_cost_rules),
            *(r.category for r in config.debt_payments.loan_rules),
        }
        required_kinds: dict[str, CategoryKind] = {
            path: CategoryKind.EXPENSE for path in expense_paths if path is not None
        }
        required_kinds[config.fallback_categories.income] = CategoryKind.INCOME
        for override in config.overrides.values():
            if override.category is not None:
                required_kinds[override.category] = (
                    CategoryKind.INCOME
                    if override.kind is OverrideKind.INCOME
                    else CategoryKind.EXPENSE
                )
        problems = []
        for path in sorted({*LEGACY_CATEGORY_MAP.values(), *config.category_paths()}):
            kind = self.kind_of(path)
            if kind is None:
                problems.append(f"unknown category {path!r}")
            elif path in required_kinds and kind is not required_kinds[path]:
                problems.append(f"category {path!r} must be an {required_kinds[path]} category")
        if problems:
            raise ConfigError("Invalid categories:\n" + "\n".join(f"  - {p}" for p in problems))


# --- Records ---------------------------------------------------------------------------------


class Rule(StrEnum):
    INCOME = "income"
    EXPENSE = "expense"
    EXPENSE_TRANSFER = "expense_transfer"
    CARD_PAYMENT = "card_payment"
    TRANSFER = "transfer"
    SAVING_TRANSFER = "saving_transfer"
    SAVING_RULE_TRANSFER = "saving_rule_transfer"
    SAVING_RULE_EXPENSE = "saving_rule_expense"
    SAVING_FALLBACK = "saving_fallback"
    DEBT_FINANCIAL_COST = "debt_financial_cost"
    DEBT_LOAN = "debt_loan"
    DEBT_RECLASSIFIED = "debt_reclassified"
    DEBT_FALLBACK = "debt_fallback"
    OVERRIDE = "override"
    EXCLUDED = "excluded"


SAVING_RULES = frozenset(
    {Rule.SAVING_RULE_TRANSFER, Rule.SAVING_RULE_EXPENSE, Rule.SAVING_FALLBACK}
)
DEBT_RULES = frozenset(
    {Rule.DEBT_FINANCIAL_COST, Rule.DEBT_LOAN, Rule.DEBT_RECLASSIFIED, Rule.DEBT_FALLBACK}
)


class Issue(StrEnum):
    NON_POSITIVE_AMOUNT = "non_positive_amount"
    INVALID_DATE = "invalid_date"
    FUTURE_DATE = "future_date"
    UNKNOWN_TYPE = "unknown_type"
    MISSING_ACCOUNT = "missing_account"
    SAME_ACCOUNT = "same_account"
    ZERO_AFTER_CONVERSION = "zero_after_conversion"
    MISSING_CATEGORY = "missing_category"
    CATEGORY_KIND_MISMATCH = "category_kind_mismatch"
    INCOME_TO_CREDIT_CARD = "income_to_credit_card"


@dataclass(frozen=True, slots=True)
class Plan:
    """What one legacy record becomes. ``kind`` is None when the record is excluded."""

    record: LegacyTransaction
    rule: Rule
    kind: TransactionKind | None
    # COP minor units: positive, except for adjustments (signed).
    amount: int
    exact_amount: bool
    # Account keys: `account` for single-entry kinds, `from_account`/`to_account` for transfers.
    account: str | None = None
    from_account: str | None = None
    to_account: str | None = None
    category: str | None = None
    issues: tuple[Issue, ...] = ()
    # Why this outcome: the matched keyword, the override note, ...
    detail: str | None = None
    # Legacy category name that had no mapping (the fallback was used).
    unmapped_category: str | None = None

    @property
    def excluded(self) -> bool:
        return self.kind is None


@dataclass(frozen=True, slots=True)
class RuleContext:
    config: MigrationConfig
    # Legacy account id -> account key.
    account_keys: Mapping[int, str]
    # Account key -> type.
    account_types: Mapping[str, AccountType]
    # Legacy category names by id.
    legacy_categories: Mapping[int, str]
    kind_of: Callable[[str], CategoryKind | None]

    def key(self, legacy_account_id: int | None) -> str | None:
        return self.account_keys.get(legacy_account_id) if legacy_account_id else None

    def is_card(self, key: str) -> bool:
        return self.account_types.get(key) is AccountType.CREDIT_CARD


class _Classifier:
    def __init__(self, record: LegacyTransaction, context: RuleContext) -> None:
        self.record = record
        self.context = context
        self.config = context.config
        self.amount, self.exact = to_minor_units(record.amount)

    def plan(
        self,
        rule: Rule,
        kind: TransactionKind | None,
        *,
        amount: int | None = None,
        account: str | None = None,
        from_account: str | None = None,
        to_account: str | None = None,
        category: str | None = None,
        issues: tuple[Issue, ...] = (),
        detail: str | None = None,
        unmapped_category: str | None = None,
    ) -> Plan:
        return Plan(
            record=self.record,
            rule=rule,
            kind=kind,
            amount=self.amount if amount is None else amount,
            exact_amount=self.exact,
            account=account,
            from_account=from_account,
            to_account=to_account,
            category=category,
            issues=issues,
            detail=detail,
            unmapped_category=unmapped_category,
        )

    def excluded(
        self, *issues: Issue, rule: Rule = Rule.EXCLUDED, detail: str | None = None
    ) -> Plan:
        return self.plan(rule, None, issues=issues, detail=detail)

    def classify(self) -> Plan:
        record = self.record
        issues: list[Issue] = []
        if self.amount <= 0:
            issues.append(Issue.NON_POSITIVE_AMOUNT)
        if record.occurred_on is None:
            issues.append(Issue.INVALID_DATE)
        elif record.occurred_on > self.config.cutoff_date:
            issues.append(Issue.FUTURE_DATE)
        override = self.config.overrides.get(record.id)
        if issues:
            return self.excluded(*issues)
        if override is not None:
            return self._override(override)
        source = self.context.key(record.from_account_id)
        target = self.context.key(record.to_account_id)
        match record.type:
            case "INCOME":
                return self._income(target)
            case "EXPENSE":
                return self._expense(source, target)
            case "TRANSFER":
                return self._transfer(Rule.TRANSFER, source, target)
            case "SAVING":
                if source is not None and target is None:
                    return self._saving_without_destination(source)
                return self._transfer(Rule.SAVING_TRANSFER, source, target)
        return self.excluded(Issue.UNKNOWN_TYPE, detail=record.type)

    # --- Kinds ---------------------------------------------------------------------------

    def _income(self, target: str | None) -> Plan:
        if target is None:
            return self.excluded(Issue.MISSING_ACCOUNT)
        choice = self._category(TransactionKind.INCOME)
        issues = choice.issues
        if self.context.is_card(target):
            issues = (*issues, Issue.INCOME_TO_CREDIT_CARD)
        return self.plan(
            Rule.INCOME,
            TransactionKind.INCOME,
            account=target,
            category=choice.path,
            issues=issues,
            detail=choice.keyword,
            unmapped_category=choice.unmapped,
        )

    def _expense(self, source: str | None, target: str | None) -> Plan:
        if source is None:
            return self.excluded(Issue.MISSING_ACCOUNT)
        if target is not None:
            rule = Rule.CARD_PAYMENT if self.context.is_card(target) else Rule.EXPENSE_TRANSFER
            return self._transfer(rule, source, target)
        legacy_category = self._legacy_category()
        if legacy_category in self.config.savings.legacy_categories:
            return self._saving_without_destination(source)
        if legacy_category in self.config.debt_payments.legacy_categories:
            return self._debt_payment(source)
        choice = self._category(TransactionKind.EXPENSE)
        return self.plan(
            Rule.EXPENSE,
            TransactionKind.EXPENSE,
            account=source,
            category=choice.path,
            issues=choice.issues,
            detail=choice.keyword,
            unmapped_category=choice.unmapped,
        )

    def _transfer(self, rule: Rule, source: str | None, target: str | None) -> Plan:
        if source is None or target is None:
            return self.excluded(Issue.MISSING_ACCOUNT)
        if source == target:
            return self.excluded(Issue.SAME_ACCOUNT)
        return self.plan(rule, TransactionKind.TRANSFER, from_account=source, to_account=target)

    def _saving_without_destination(self, source: str) -> Plan:
        savings = self.config.savings
        found = first_match(savings.rules, self.record.title)
        if found is None:
            return self.plan(
                Rule.SAVING_FALLBACK,
                TransactionKind.EXPENSE,
                account=source,
                category=savings.fallback_category,
            )
        rule, keyword = found
        if rule.transfer_to is not None:
            if rule.transfer_to == source:
                return self.excluded(Issue.SAME_ACCOUNT, detail=keyword)
            return self.plan(
                Rule.SAVING_RULE_TRANSFER,
                TransactionKind.TRANSFER,
                from_account=source,
                to_account=rule.transfer_to,
                detail=keyword,
            )
        return self.plan(
            Rule.SAVING_RULE_EXPENSE,
            TransactionKind.EXPENSE,
            account=source,
            category=rule.category,
            detail=keyword,
        )

    def _debt_payment(self, source: str) -> Plan:
        debt = self.config.debt_payments
        title = self.record.title
        expense = TransactionKind.EXPENSE
        found = first_match((*debt.financial_cost_rules, *FINANCIAL_COST_RULES), title)
        if found is not None:
            rule, keyword = found
            return self.plan(
                Rule.DEBT_FINANCIAL_COST,
                expense,
                account=source,
                category=rule.category,
                detail=keyword,
            )
        found = first_match(debt.loan_rules, title)
        loan_keyword = matching_keyword(LOAN_KEYWORDS, title)
        if found is not None or loan_keyword is not None:
            category = found[0].category if found is not None else debt.loan_category
            return self.plan(
                Rule.DEBT_LOAN,
                expense,
                account=source,
                category=category,
                detail=found[1] if found is not None else loan_keyword,
            )
        found = self._category_rule(expense)
        if found is not None:
            rule, keyword = found
            return self.plan(
                Rule.DEBT_RECLASSIFIED,
                expense,
                account=source,
                category=rule.category,
                detail=keyword,
            )
        return self.plan(
            Rule.DEBT_FALLBACK, expense, account=source, category=debt.fallback_category
        )

    def _override(self, override: Override) -> Plan:
        note = override.note
        if override.kind is OverrideKind.SKIP:
            return self.excluded(rule=Rule.OVERRIDE, detail=note)
        source = override.from_account or self.context.key(self.record.from_account_id)
        target = override.to_account or self.context.key(self.record.to_account_id)
        if override.kind is OverrideKind.TRANSFER:
            if source is None or target is None:
                return self.excluded(Issue.MISSING_ACCOUNT, rule=Rule.OVERRIDE, detail=note)
            if source == target:
                return self.excluded(Issue.SAME_ACCOUNT, rule=Rule.OVERRIDE, detail=note)
            return self.plan(
                Rule.OVERRIDE,
                TransactionKind.TRANSFER,
                from_account=source,
                to_account=target,
                detail=note,
            )
        kind = TransactionKind(override.kind.value)
        incoming = kind in (TransactionKind.INCOME, TransactionKind.REFUND)
        default_account = (target or source) if incoming else (source or target)
        account = override.account or default_account
        if account is None:
            return self.excluded(Issue.MISSING_ACCOUNT, rule=Rule.OVERRIDE, detail=note)
        if kind is TransactionKind.ADJUSTMENT:
            # Legacy income added money; every other type took it out.
            sign = 1 if self.record.type == "INCOME" else -1
            return self.plan(
                Rule.OVERRIDE, kind, account=account, amount=sign * self.amount, detail=note
            )
        choice = _CategoryChoice(override.category) if override.category else None
        if choice is None:
            category_kind = (
                TransactionKind.INCOME
                if kind is TransactionKind.INCOME
                else TransactionKind.EXPENSE
            )
            choice = self._category(category_kind)
        return self.plan(
            Rule.OVERRIDE,
            kind,
            account=account,
            category=choice.path,
            issues=choice.issues,
            detail=note,
            unmapped_category=choice.unmapped,
        )

    # --- Categories ----------------------------------------------------------------------

    def _legacy_category(self) -> str | None:
        category_id = self.record.category_id
        return self.context.legacy_categories.get(category_id) if category_id else None

    def _category_rule(self, kind: TransactionKind) -> tuple[KeywordRule, str] | None:
        wanted = CategoryKind.INCOME if kind is TransactionKind.INCOME else CategoryKind.EXPENSE
        rules = (
            rule
            for rule in self.config.category_rules
            if rule.category is not None and self.context.kind_of(rule.category) is wanted
        )
        return first_match(rules, self.record.title)

    def _category(self, kind: TransactionKind) -> "_CategoryChoice":
        """Category of an income or expense: a title rule, else the mapped legacy category,
        else the fallback. Problems with the legacy category are reported either way."""
        income = kind is TransactionKind.INCOME
        wanted = CategoryKind.INCOME if income else CategoryKind.EXPENSE
        legacy_name = self._legacy_category()
        mapped = None
        issues: tuple[Issue, ...] = ()
        if legacy_name is None:
            issues = (Issue.MISSING_CATEGORY,)
        else:
            mapped = self.config.category_map.get(legacy_name) or LEGACY_CATEGORY_MAP.get(
                legacy_name
            )
            if mapped is not None and self.context.kind_of(mapped) is not wanted:
                issues, mapped = (Issue.CATEGORY_KIND_MISMATCH,), None

        found = self._category_rule(kind)
        if found is not None:
            rule, keyword = found
            assert rule.category is not None
            return _CategoryChoice(rule.category, issues=issues, keyword=keyword)
        if mapped is not None:
            return _CategoryChoice(mapped)
        fallbacks = self.config.fallback_categories
        fallback = fallbacks.income if income else fallbacks.expense
        unmapped = legacy_name if not issues else None
        return _CategoryChoice(fallback, issues=issues, unmapped=unmapped)


class _CategoryChoice(NamedTuple):
    path: str
    issues: tuple[Issue, ...] = ()
    # Legacy category name without a mapping (the fallback was used).
    unmapped: str | None = None
    # Title keyword of the category rule that chose the path.
    keyword: str | None = None


def classify(record: LegacyTransaction, context: RuleContext) -> Plan:
    return _Classifier(record, context).classify()


def accounts_with_movements(plans: Iterable[Plan]) -> set[str]:
    """Keys of the accounts that at least one imported record writes to."""
    return {
        key
        for plan in plans
        if not plan.excluded
        for key in (plan.account, plan.from_account, plan.to_account)
        if key is not None
    }


@dataclass(frozen=True, slots=True)
class LegacyOpening:
    """The initial balance of a legacy account that is not a credit card (a card's legacy
    `initial_balance` was its credit limit)."""

    spec: AccountSpec
    on: date
    # COP minor units, signed.
    amount: int
    exact_amount: bool


def legacy_openings(
    legacy: LegacyData, specs: Iterable[AccountSpec], plans: Iterable[Plan], cutoff: date
) -> list[LegacyOpening]:
    """Initial balances dated when the legacy account was created, or on its first movement
    when that is earlier (some movements were back-dated)."""
    first: dict[str, date] = {}
    for plan in plans:
        day = plan.record.occurred_on
        if plan.excluded or day is None:
            continue
        for key in (plan.account, plan.from_account, plan.to_account):
            if key is not None and (key not in first or day < first[key]):
                first[key] = day
    accounts = {account.id: account for account in legacy.accounts}
    openings = []
    for spec in specs:
        source = accounts.get(spec.legacy_id) if spec.legacy_id is not None else None
        if source is None or spec.type is AccountType.CREDIT_CARD:
            continue
        amount, exact = to_minor_units(source.initial_balance)
        if amount == 0:
            continue
        days = [day for day in (source.created_on, first.get(spec.key)) if day is not None]
        on = min(days) if days else cutoff
        openings.append(LegacyOpening(spec=spec, on=on, amount=amount, exact_amount=exact))
    return openings


def first_rate_day(
    plans: Iterable[Plan],
    openings: Iterable[LegacyOpening],
    foreign_keys: set[str],
    cutoff: date,
) -> date:
    """First day that needs a rate: the earliest movement touching a foreign-currency account,
    or the cutoff date (for its adjustments)."""
    days = [cutoff, *(o.on for o in openings if o.spec.key in foreign_keys)]
    for plan in plans:
        keys = {plan.account, plan.from_account, plan.to_account}
        if not plan.excluded and keys & foreign_keys and plan.record.occurred_on is not None:
            days.append(plan.record.occurred_on)
    return min(days)
