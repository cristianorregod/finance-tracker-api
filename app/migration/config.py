"""Migration settings: a JSON file kept outside the repository.

It holds everything personal the migration needs (account names, real balances, title
keywords tied to people or funds, per-record decisions). The schema is documented with a
fictional example in docs/design/phase-3-migration.md.
"""

from datetime import date
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.accounts.domain import AccountType
from app.migration.errors import ConfigError

DEFAULT_EXPENSE_FALLBACK = "Otros gastos"
DEFAULT_INCOME_FALLBACK = "Ingresos > Otros ingresos"
DEFAULT_LOAN_CATEGORY = "Créditos > Otros créditos"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AccountConfig(_Model):
    # Identifier used by rules and overrides.
    key: str = Field(min_length=1, max_length=40)
    # None for accounts that do not exist in the legacy database.
    legacy_id: int | None = None
    # Defaults to the legacy name; required for new accounts.
    name: str | None = None
    # Defaults to the mapping of the legacy account type; required for new accounts.
    type: AccountType | None = None
    currency: str
    # Real balance at the cutoff date (decimal string). Credit cards use `debt` instead.
    balance: str | None = None
    debt: str | None = None
    credit_limit: str | None = None
    statement_day: int | None = None
    payment_due_day: int | None = None
    institution: str | None = None
    include_in_net_worth: bool = True
    # Archive after the migration (only allowed with a zero real balance).
    archive: bool = False

    @model_validator(mode="after")
    def _check(self) -> "AccountConfig":
        if self.legacy_id is None and (self.name is None or self.type is None):
            raise ValueError(f"account {self.key!r}: new accounts need a name and a type")
        if (self.balance is None) == (self.debt is None):
            raise ValueError(f"account {self.key!r}: set exactly one of balance or debt")
        return self


class KeywordRule(_Model):
    """Matches when the title contains any keyword (ignoring case and accents)."""

    keywords: tuple[str, ...] = Field(min_length=1)
    category: str | None = None
    # Savings rules only: key of the destination account.
    transfer_to: str | None = None

    @model_validator(mode="after")
    def _check(self) -> "KeywordRule":
        if any(not keyword.strip() for keyword in self.keywords):
            raise ValueError("keywords must not be blank")
        if (self.category is None) == (self.transfer_to is None):
            raise ValueError(
                f"rule {list(self.keywords)}: set exactly one of category or transfer_to"
            )
        return self


class FallbackCategories(_Model):
    expense: str = DEFAULT_EXPENSE_FALLBACK
    income: str = DEFAULT_INCOME_FALLBACK


class SavingsConfig(_Model):
    # Legacy expense categories treated like SAVING records without a destination.
    legacy_categories: tuple[str, ...] = ("Savings",)
    rules: tuple[KeywordRule, ...] = ()
    fallback_category: str = DEFAULT_EXPENSE_FALLBACK


class DebtPaymentsConfig(_Model):
    # Legacy expense categories whose records are split by title.
    legacy_categories: tuple[str, ...] = ("Debt Payments",)
    # Checked before the generic financial-cost keywords.
    financial_cost_rules: tuple[KeywordRule, ...] = ()
    # Checked before the generic loan keywords; choose the Créditos subcategory.
    loan_rules: tuple[KeywordRule, ...] = ()
    loan_category: str = DEFAULT_LOAN_CATEGORY
    fallback_category: str = DEFAULT_EXPENSE_FALLBACK


class OverrideKind(StrEnum):
    SKIP = "skip"
    INCOME = "income"
    EXPENSE = "expense"
    REFUND = "refund"
    TRANSFER = "transfer"
    ADJUSTMENT = "adjustment"


class Override(_Model):
    """Fixed outcome for one legacy record. Accounts default to the legacy ones."""

    kind: OverrideKind
    account: str | None = None
    from_account: str | None = None
    to_account: str | None = None
    category: str | None = None
    note: str | None = None

    @model_validator(mode="after")
    def _check(self) -> "Override":
        transfer_fields = (self.from_account, self.to_account)
        if self.kind is OverrideKind.SKIP and any(
            value is not None for value in (self.account, *transfer_fields, self.category)
        ):
            raise ValueError("skip overrides only accept a note")
        if self.kind is OverrideKind.TRANSFER and (
            self.account is not None or self.category is not None
        ):
            raise ValueError("transfer overrides use from_account / to_account, not account")
        if self.kind is not OverrideKind.TRANSFER and any(v is not None for v in transfer_fields):
            raise ValueError("from_account / to_account are only allowed on transfer overrides")
        if self.kind is OverrideKind.ADJUSTMENT and self.category is not None:
            raise ValueError("adjustment overrides take no category")
        return self


class UserConfig(_Model):
    # Defaults to DEFAULT_TIMEZONE.
    timezone: str | None = None


class MigrationConfig(_Model):
    version: Literal[1] = 1
    cutoff_date: date
    user: UserConfig = UserConfig()
    accounts: tuple[AccountConfig, ...] = Field(min_length=1)
    # Legacy category name -> "Group > Category" (extends and overrides the built-in table).
    category_map: dict[str, str] = {}
    # Title rules for income and expenses; a rule only applies to movements of its kind.
    category_rules: tuple[KeywordRule, ...] = ()
    fallback_categories: FallbackCategories = FallbackCategories()
    savings: SavingsConfig = SavingsConfig()
    debt_payments: DebtPaymentsConfig = DebtPaymentsConfig()
    # Keyed by legacy transaction id.
    overrides: dict[int, Override] = {}
    # Free text, ignored.
    notes: Any = None

    @model_validator(mode="after")
    def _check_references(self) -> "MigrationConfig":
        keys = [account.key for account in self.accounts]
        duplicated = sorted({key for key in keys if keys.count(key) > 1})
        if duplicated:
            raise ValueError(f"duplicated account keys: {duplicated}")
        legacy_ids = [a.legacy_id for a in self.accounts if a.legacy_id is not None]
        duplicated_ids = sorted({i for i in legacy_ids if legacy_ids.count(i) > 1})
        if duplicated_ids:
            raise ValueError(f"legacy accounts mapped more than once: {duplicated_ids}")

        known = set(keys)
        references = [rule.transfer_to for rule in self.savings.rules]
        for override in self.overrides.values():
            references.extend((override.account, override.from_account, override.to_account))
        unknown = sorted({ref for ref in references if ref is not None and ref not in known})
        if unknown:
            raise ValueError(f"unknown account keys: {unknown}")

        category_only = (
            *self.category_rules,
            *self.debt_payments.financial_cost_rules,
            *self.debt_payments.loan_rules,
        )
        if any(rule.transfer_to is not None for rule in category_only):
            raise ValueError("only savings rules accept transfer_to")
        return self

    def category_paths(self) -> set[str]:
        """Every category path the settings refer to."""
        paths = {
            *self.category_map.values(),
            self.fallback_categories.expense,
            self.fallback_categories.income,
            self.savings.fallback_category,
            self.debt_payments.loan_category,
            self.debt_payments.fallback_category,
        }
        rules = (
            *self.category_rules,
            *self.savings.rules,
            *self.debt_payments.financial_cost_rules,
            *self.debt_payments.loan_rules,
        )
        paths.update(rule.category for rule in rules if rule.category is not None)
        paths.update(o.category for o in self.overrides.values() if o.category is not None)
        return paths


def _describe(error: ValidationError) -> str:
    lines = []
    for item in error.errors():
        location = ".".join(str(part) for part in item["loc"]) or "(root)"
        lines.append(f"  - {location}: {item['msg']}")
    return "\n".join(lines)


def load_config(path: Path) -> MigrationConfig:
    if not path.is_file():
        raise ConfigError(f"Migration config not found: {path}")
    try:
        return MigrationConfig.model_validate_json(path.read_text(encoding="utf-8"))
    except ValidationError as exc:
        raise ConfigError(f"Invalid migration config {path.name}:\n{_describe(exc)}") from exc
