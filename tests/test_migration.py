"""Phase 3 migration: mapping rules and import (synthetic legacy database)."""

import hashlib
import json
from datetime import date
from pathlib import Path

import pytest
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import cli
from app.accounts.infrastructure import AccountModel
from app.categories.defaults import DEFAULT_CATEGORY_TREE
from app.categories.infrastructure import CategoryModel
from app.core.config import Settings
from app.currencies.infrastructure import ExchangeRateModel, SqlAlchemyExchangeRateRepository
from app.currencies.service import TrmSyncService
from app.identity.infrastructure import UserModel
from app.migration.config import load_config
from app.migration.errors import ConfigError
from app.migration.infrastructure import build_migration_service
from app.migration.legacy import read_legacy
from app.migration.rules import Issue, Rule, matching_keyword, normalize_text, to_minor_units
from app.migration.service import MigrationResult, Status
from app.transactions.infrastructure import TransactionModel
from tests.migration_support import (
    BASE_CONFIG,
    LEGACY_PASSWORD_HASH,
    LEGACY_TRANSACTIONS,
    TRM_QUOTES,
    build_legacy_database,
    write_config,
)
from tests.support import FakeTrmSource, FrozenClock

EXCLUDED_IDS = {24, 25, 26, 27, 28, 29, 33}
LEGACY_COUNT = 33
CREATED_COUNT = LEGACY_COUNT - len(EXCLUDED_IDS)

# source_ref -> (kind, {account name: signed minor units}, category path)
EXPECTED_MOVEMENTS: dict[str, tuple[str, dict[str, int], str | None]] = {
    "1": ("income", {"Banco Nuevo": 500_000_000}, "Ingresos > Salario"),
    "2": ("expense", {"Tarjeta Demo": -20_000_000}, "Alimentación > Mercado"),
    "3": ("transfer", {"Banco Nuevo": -15_000_000, "Tarjeta Demo": 15_000_000}, None),
    "4": ("transfer", {"Banco Nuevo": -10_000_000, "Efectivo Demo": 10_000_000}, None),
    "5": ("transfer", {"Banco Nuevo": -5_000_000, "Billetera Demo": 5_000_000}, None),
    # COP 410.000 at 4.100 COP/USD = USD 100.00
    "6": ("transfer", {"Banco Nuevo": -41_000_000, "Broker Demo": 10_000}, None),
    "7": ("transfer", {"Banco Nuevo": -30_000_000, "Fondo Viaje": 30_000_000}, None),
    "8": ("expense", {"Banco Nuevo": -8_000_000}, "Regalos y donaciones"),
    "9": ("expense", {"Banco Nuevo": -2_000_000}, "Otros gastos"),
    "10": ("expense", {"Banco Nuevo": -50_000_000}, "Educación > Colegio y jardín"),
    "11": ("expense", {"Tarjeta Demo": -1_234_500}, "Costos financieros > Intereses"),
    "12": ("expense", {"Tarjeta Demo": -590_000}, "Costos financieros > Seguros deudores"),
    "13": ("expense", {"Banco Nuevo": -745_000}, "Costos financieros > Cuota de manejo"),
    "14": ("expense", {"Banco Nuevo": -152_700}, "Costos financieros > 4x1000"),
    "15": ("expense", {"Banco Nuevo": -30_000_000}, "Créditos > Vehículo"),
    "16": ("expense", {"Banco Nuevo": -20_000_000}, "Créditos > Otros créditos"),
    "17": ("expense", {"Banco Nuevo": -9_000_000}, "Impuestos"),
    "18": ("expense", {"Banco Nuevo": -1_000_000}, "Otros gastos"),
    "19": ("expense", {"Banco Nuevo": -4_000_000}, "Otros gastos"),
    "20": ("transfer", {"Banco Nuevo": -10_000_000, "Fondo Viaje": 10_000_000}, None),
    "21": ("expense", {"Efectivo Demo": -1_500_000}, "Otros gastos"),
    "22": ("income", {"Tarjeta Demo": 3_000_000}, "Ingresos > Otros ingresos"),
    "23": ("income", {"Banco Nuevo": 10_000_000}, "Ingresos > Otros ingresos"),
    "30": ("expense", {"Banco Nuevo": -1_234_550}, "Alimentación > Restaurantes"),
    "31": ("income", {"Cuenta Vieja": 1_000_000}, "Ingresos"),
    "32": ("expense", {"Cuenta Vieja": -1_000_000}, "Alimentación > Mercado"),
}

# legacy id -> (rule, issues)
EXPECTED_RULES: dict[int, tuple[Rule, tuple[Issue, ...]]] = {
    1: (Rule.INCOME, ()),
    2: (Rule.EXPENSE, ()),
    3: (Rule.CARD_PAYMENT, ()),
    4: (Rule.EXPENSE_TRANSFER, ()),
    5: (Rule.TRANSFER, ()),
    6: (Rule.SAVING_TRANSFER, ()),
    7: (Rule.SAVING_RULE_TRANSFER, ()),
    8: (Rule.SAVING_RULE_EXPENSE, ()),
    9: (Rule.SAVING_FALLBACK, ()),
    10: (Rule.OVERRIDE, ()),
    11: (Rule.DEBT_FINANCIAL_COST, ()),
    12: (Rule.DEBT_FINANCIAL_COST, ()),
    13: (Rule.DEBT_FINANCIAL_COST, ()),
    14: (Rule.DEBT_FINANCIAL_COST, ()),
    15: (Rule.DEBT_LOAN, ()),
    16: (Rule.DEBT_LOAN, ()),
    17: (Rule.DEBT_RECLASSIFIED, ()),
    18: (Rule.DEBT_FALLBACK, ()),
    19: (Rule.EXPENSE, ()),
    20: (Rule.SAVING_RULE_TRANSFER, ()),
    21: (Rule.EXPENSE, (Issue.MISSING_CATEGORY,)),
    22: (Rule.INCOME, (Issue.MISSING_CATEGORY, Issue.INCOME_TO_CREDIT_CARD)),
    23: (Rule.INCOME, (Issue.CATEGORY_KIND_MISMATCH,)),
    24: (Rule.EXCLUDED, (Issue.NON_POSITIVE_AMOUNT,)),
    25: (Rule.EXCLUDED, (Issue.NON_POSITIVE_AMOUNT,)),
    26: (Rule.EXCLUDED, (Issue.FUTURE_DATE,)),
    27: (Rule.EXCLUDED, (Issue.MISSING_ACCOUNT,)),
    28: (Rule.EXCLUDED, (Issue.MISSING_ACCOUNT,)),
    29: (Rule.EXCLUDED, (Issue.SAME_ACCOUNT,)),
    30: (Rule.EXPENSE, ()),
    31: (Rule.INCOME, ()),
    32: (Rule.EXPENSE, ()),
    33: (Rule.OVERRIDE, ()),
}


@pytest.fixture
def legacy_path(tmp_path: Path) -> Path:
    return build_legacy_database(tmp_path / "legacy.sqlite")


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    return write_config(tmp_path / "migration.json")


def migrate(
    settings: Settings,
    legacy: Path,
    config: Path,
    *extra: str,
    source: FakeTrmSource | None = None,
) -> int:
    return cli.main(
        ["migrate-legacy", "--source", str(legacy), "--config", str(config), *extra],
        settings=settings,
        trm_source=source or FakeTrmSource(TRM_QUOTES),
    )


def run_service(app: FastAPI, legacy: Path, config: Path, clock: FrozenClock) -> MigrationResult:
    with app.state.session_factory() as session:

        def sync(start: date, end: date) -> str:
            TrmSyncService(
                rates=SqlAlchemyExchangeRateRepository(session),
                source=FakeTrmSource(TRM_QUOTES),
                clock=clock,
            ).sync(start, end)
            return "synced"

        service = build_migration_service(
            session, clock, default_timezone="America/Bogota", sync_rates=sync
        )
        result = service.run(read_legacy(legacy), load_config(config))
        session.commit()
    return result


def category_paths(session: Session) -> dict[int, str]:
    rows = list(session.scalars(select(CategoryModel)))
    names = {row.id: row.name for row in rows}
    return {
        row.id: row.name if row.parent_id is None else f"{names[row.parent_id]} > {row.name}"
        for row in rows
    }


def migrated_movements(app: FastAPI) -> dict[str, tuple[str, dict[str, int], str | None]]:
    with app.state.session_factory() as session:
        paths = category_paths(session)
        accounts = {row.id: row.name for row in session.scalars(select(AccountModel))}
        rows = session.scalars(
            select(TransactionModel).where(TransactionModel.source == "migration")
        )
        return {
            row.source_ref or "": (
                row.kind,
                {accounts[entry.account_id]: entry.amount for entry in row.entries},
                paths.get(row.category_id) if row.category_id is not None else None,
            )
            for row in rows
        }


def table_counts(app: FastAPI) -> dict[str, int]:
    models = {
        "users": UserModel,
        "accounts": AccountModel,
        "categories": CategoryModel,
        "transactions": TransactionModel,
        "exchange_rates": ExchangeRateModel,
    }
    with app.state.session_factory() as session:
        return {
            name: session.scalar(select(func.count()).select_from(model)) or 0
            for name, model in models.items()
        }


# --- Pure helpers ----------------------------------------------------------------------------


def test_keywords_match_ignoring_case_and_accents() -> None:
    assert normalize_text("  Cuota  CRÉDITO ") == "cuota credito"
    assert matching_keyword(["interes"], "Interés y seguro TC") == "interes"
    assert matching_keyword(["préstamo"], "PRESTAMO familiar") == "préstamo"
    assert matching_keyword(["moto"], "Mercado") is None


@pytest.mark.parametrize(
    ("amount", "expected"),
    [(45000.0, (4_500_000, True)), (12345.5, (1_234_550, False)), (0.1, (10, False))],
)
def test_legacy_floats_become_cents_flagging_fractions(
    amount: float, expected: tuple[int, bool]
) -> None:
    assert to_minor_units(amount) == expected


# --- Import ----------------------------------------------------------------------------------


def test_each_rule_maps_records_to_the_expected_movements(
    app: FastAPI, settings: Settings, legacy_path: Path, config_path: Path
) -> None:
    assert migrate(settings, legacy_path, config_path) == 0

    assert migrated_movements(app) == EXPECTED_MOVEMENTS


def test_records_keep_their_rule_issues_and_details(
    app: FastAPI, legacy_path: Path, config_path: Path, clock: FrozenClock
) -> None:
    result = run_service(app, legacy_path, config_path, clock)

    outcomes = {record.plan.record.id: record for record in result.records}
    assert {i: (o.plan.rule, o.issues) for i, o in outcomes.items()} == EXPECTED_RULES
    assert {i for i, o in outcomes.items() if o.status is Status.EXCLUDED} == EXCLUDED_IDS
    assert outcomes[19].plan.unmapped_category == "Insurance"
    assert outcomes[1].plan.detail == "salario"
    assert outcomes[15].plan.detail == "moto"
    assert outcomes[17].plan.detail == "impuesto"
    assert outcomes[7].plan.detail == "viaje"
    assert outcomes[10].plan.detail == "No era ahorro"
    assert [i for i, o in outcomes.items() if not o.plan.exact_amount] == [30]
    assert result.skipped_tables == {"budgets": 2, "budget_cycles": 1, "recurring_expenses": 0}


def test_legacy_title_and_description_become_description_and_notes(
    app: FastAPI, settings: Settings, legacy_path: Path, config_path: Path
) -> None:
    migrate(settings, legacy_path, config_path)

    with app.state.session_factory() as session:
        row = session.scalar(select(TransactionModel).where(TransactionModel.source_ref == "2"))
    assert row is not None
    assert (row.description, row.notes, row.occurred_on) == (
        "Mercado semana",
        "nota de prueba",
        date(2026, 1, 3),
    )


def test_user_is_copied_with_its_hash_and_the_default_categories(
    app: FastAPI, settings: Settings, legacy_path: Path, config_path: Path
) -> None:
    migrate(settings, legacy_path, config_path)

    with app.state.session_factory() as session:
        user = session.scalars(select(UserModel)).one()
        categories = session.scalar(select(func.count()).select_from(CategoryModel))
    default_count = sum(1 + len(group.children) for group in DEFAULT_CATEGORY_TREE)
    assert (user.email, user.role, user.password_hash) == (
        "owner@example.com",
        "ADMIN",
        LEGACY_PASSWORD_HASH,
    )
    assert (user.base_currency, user.timezone) == ("COP", "America/Bogota")
    assert categories == default_count


def test_accounts_get_types_card_details_and_new_accounts(
    app: FastAPI, settings: Settings, legacy_path: Path, config_path: Path
) -> None:
    migrate(settings, legacy_path, config_path)

    with app.state.session_factory() as session:
        accounts = {row.name: row for row in session.scalars(select(AccountModel))}
    assert {name: (row.type, row.currency) for name, row in accounts.items()} == {
        "Banco Nuevo": ("savings", "COP"),
        "Tarjeta Demo": ("credit_card", "COP"),
        "Billetera Demo": ("digital_wallet", "COP"),
        "Efectivo Demo": ("cash", "COP"),
        "Broker Demo": ("investment", "USD"),
        "Cuenta Vieja": ("savings", "COP"),
        "Fondo Viaje": ("savings", "COP"),
        "Cuenta USD": ("investment", "USD"),
    }
    card = accounts["Tarjeta Demo"]
    assert (card.credit_limit, card.statement_day, card.payment_due_day) == (300_000_000, 20, 5)


def test_cop_inflows_to_a_usd_account_become_cross_currency_transfers(
    app: FastAPI, settings: Settings, legacy_path: Path, config_path: Path
) -> None:
    source = FakeTrmSource(TRM_QUOTES)

    migrate(settings, legacy_path, config_path, source=source)

    with app.state.session_factory() as session:
        row = session.scalar(select(TransactionModel).where(TransactionModel.source_ref == "6"))
        assert row is not None
        entries = {(e.account.currency, e.amount, e.amount_base) for e in row.entries}
    # The USD leg is valued at the COP actually paid.
    assert entries == {("COP", -41_000_000, -41_000_000), ("USD", 10_000, 41_000_000)}
    # From a week before the first USD movement to the cutoff date.
    assert source.requests == [(date(2025, 12, 29), date(2026, 1, 31))]


def test_a_second_run_skips_everything_already_imported(
    app: FastAPI,
    settings: Settings,
    legacy_path: Path,
    config_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert migrate(settings, legacy_path, config_path) == 0
    first = (table_counts(app), migrated_movements(app))
    assert migrate(settings, legacy_path, config_path) == 0

    assert (table_counts(app), migrated_movements(app)) == first
    first_line, second_line = capsys.readouterr().out.strip().splitlines()
    assert first_line == (
        f"Legacy migration (committed): {LEGACY_COUNT} records: {CREATED_COUNT} created, "
        f"0 already imported, {len(EXCLUDED_IDS)} excluded; 8 accounts (8 created)"
    )
    assert second_line == (
        f"Legacy migration (committed): {LEGACY_COUNT} records: 0 created, "
        f"{CREATED_COUNT} already imported, {len(EXCLUDED_IDS)} excluded; 8 accounts (0 created)"
    )


def test_new_legacy_records_are_imported_on_a_later_run(
    app: FastAPI, settings: Settings, tmp_path: Path, config_path: Path
) -> None:
    migrate(
        settings, build_legacy_database(tmp_path / "a.sqlite", LEGACY_TRANSACTIONS[:5]), config_path
    )
    migrate(settings, build_legacy_database(tmp_path / "b.sqlite"), config_path)

    assert migrated_movements(app) == EXPECTED_MOVEMENTS


def test_dry_run_writes_nothing_to_the_target(
    app: FastAPI,
    settings: Settings,
    legacy_path: Path,
    config_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert migrate(settings, legacy_path, config_path, "--dry-run") == 0

    assert set(table_counts(app).values()) == {0}
    assert capsys.readouterr().out.startswith("Legacy migration (dry run, nothing written): ")


def test_the_legacy_database_is_only_read(
    app: FastAPI, settings: Settings, legacy_path: Path, config_path: Path
) -> None:
    before = hashlib.sha256(legacy_path.read_bytes()).hexdigest()

    migrate(settings, legacy_path, config_path)

    assert hashlib.sha256(legacy_path.read_bytes()).hexdigest() == before


# --- Failures --------------------------------------------------------------------------------


def _assert_fails_without_writing(
    app: FastAPI, capsys: pytest.CaptureFixture[str], exit_code: int, message: str
) -> None:
    assert exit_code == 1
    assert message in capsys.readouterr().err
    assert set(table_counts(app).values()) == {0}


def test_every_legacy_account_must_be_configured(
    app: FastAPI,
    settings: Settings,
    legacy_path: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    accounts = [a for a in BASE_CONFIG["accounts"] if a.get("legacy_id") != 6]
    config = write_config(tmp_path / "c.json", accounts=accounts)

    exit_code = migrate(settings, legacy_path, config)

    _assert_fails_without_writing(
        app, capsys, exit_code, "legacy accounts missing from the config: [6]"
    )


def test_unknown_category_paths_are_rejected_before_writing(
    app: FastAPI,
    settings: Settings,
    legacy_path: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = write_config(tmp_path / "c.json", category_map={"Insurance": "Seguros > Hogar"})

    exit_code = migrate(settings, legacy_path, config)

    _assert_fails_without_writing(app, capsys, exit_code, "unknown category 'Seguros > Hogar'")


def test_trm_failures_abort_the_whole_run(
    app: FastAPI,
    settings: Settings,
    legacy_path: Path,
    config_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = migrate(
        settings, legacy_path, config_path, source=FakeTrmSource(error="HTTP Error 503")
    )

    _assert_fails_without_writing(app, capsys, exit_code, "Could not fetch the TRM")


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        (
            {"accounts": [{"key": "x", "currency": "COP", "balance": "1"}]},
            "new accounts need a name and a type",
        ),
        (
            {
                "accounts": [
                    {"key": "x", "legacy_id": 1, "currency": "COP", "balance": "1", "debt": "1"}
                ]
            },
            "set exactly one of balance or debt",
        ),
        ({"overrides": {"5": {"kind": "skip", "category": "Impuestos"}}}, "only accept a note"),
        ({"overrides": {"5": {"kind": "transfer", "to_account": "nope"}}}, "unknown account"),
        (
            {
                "savings": {
                    "rules": [{"keywords": ["x"], "transfer_to": "banco", "category": "Impuestos"}]
                }
            },
            "exactly one of category or transfer_to",
        ),
    ],
)
def test_invalid_settings_are_reported(
    tmp_path: Path, changes: dict[str, object], message: str
) -> None:
    path = write_config(tmp_path / "c.json", **changes)

    with pytest.raises(ConfigError, match=message):
        load_config(path)


def test_settings_keys_are_legacy_ids(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path / "c.json"))

    assert set(config.overrides) == {10, 33}
    assert json.loads((tmp_path / "c.json").read_text())["notes"] == ["ignored"]
