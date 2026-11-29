"""Phase 3 migration: reconciliation, archiving and the review report."""

import stat
from datetime import date
from pathlib import Path

import pytest
from fastapi import FastAPI
from sqlalchemy import select

from app.accounts.infrastructure import AccountModel, SqlAlchemyAccountRepository
from app.core.config import Settings
from app.currencies.domain import COP, USD, Money
from app.identity.infrastructure import UserModel
from app.migration.config import load_config
from app.migration.errors import ConfigError
from app.migration.report import PROJECT_ROOT
from app.migration.service import AdjustmentAction
from app.reports.api import build_report_service
from app.transactions.infrastructure import TransactionModel
from tests.migration_support import (
    BASE_CONFIG,
    LEGACY_TRANSACTIONS,
    build_legacy_database,
    migrate,
    migrated_movements,
    run_service,
    table_counts,
    write_config,
)
from tests.support import FrozenClock

CUTOFF = date(2026, 1, 31)

# account name -> (computed, real, adjustment, action, archived), in minor units
EXPECTED_RECONCILIATION = {
    "Banco Nuevo": (272_867_750, 400_000_000, 127_132_250, AdjustmentAction.CREATED, False),
    "Tarjeta Demo": (-3_824_500, -25_000_000, -21_175_500, AdjustmentAction.CREATED, False),
    "Billetera Demo": (5_000_000, 5_000_000, 0, AdjustmentAction.NOT_NEEDED, False),
    # Includes the legacy initial balance (20.000).
    "Efectivo Demo": (10_500_000, 8_000_000, -2_500_000, AdjustmentAction.CREATED, False),
    "Broker Demo": (10_000, 10_000, 0, AdjustmentAction.NOT_NEEDED, False),
    "Cuenta Vieja": (0, 0, 0, AdjustmentAction.NOT_NEEDED, True),
    "Fondo Viaje": (40_000_000, 50_000_000, 10_000_000, AdjustmentAction.CREATED, False),
    "Cuenta USD": (0, 2_550, 2_550, AdjustmentAction.CREATED, False),
}

# Real balances of the settings, in minor units of each account currency.
REAL_BALANCES = {name: values[1] for name, values in EXPECTED_RECONCILIATION.items()}


@pytest.fixture
def legacy_path(tmp_path: Path) -> Path:
    return build_legacy_database(tmp_path / "legacy.sqlite")


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    return write_config(tmp_path / "migration.json")


def _with_account(key: str, **changes: object) -> list[dict[str, object]]:
    return [
        {**account, **changes} if account["key"] == key else account
        for account in BASE_CONFIG["accounts"]
    ]


# --- Reconciliation --------------------------------------------------------------------------


def test_one_adjustment_per_account_brings_balances_to_the_real_ones(
    app: FastAPI, legacy_path: Path, config_path: Path, clock: FrozenClock
) -> None:
    result = run_service(app, legacy_path, config_path, clock)

    actual = {
        item.outcome.spec.name: (
            item.computed.amount,
            item.real.amount,
            item.adjustment.amount,
            item.action,
            item.archived,
        )
        for item in result.reconciliations
    }
    assert actual == EXPECTED_RECONCILIATION
    assert all(item.final == item.real for item in result.reconciliations)
    assert result.adjustments == 5


def test_adjustments_are_dated_on_the_cutoff_and_named_by_account_history(
    app: FastAPI, settings: Settings, legacy_path: Path, config_path: Path
) -> None:
    migrate(settings, legacy_path, config_path)

    with app.state.session_factory() as session:
        names = {row.id: row.name for row in session.scalars(select(AccountModel))}
        rows = session.scalars(
            select(TransactionModel).where(TransactionModel.source_ref.like("reconcile:%"))
        ).all()
        adjustments = {
            names[row.entries[0].account_id]: (
                row.kind,
                row.description,
                row.occurred_on,
                row.source_ref,
                row.entries[0].amount,
            )
            for row in rows
        }
    ids = {name: account_id for account_id, name in names.items()}
    assert adjustments == {
        name: (
            "adjustment",
            # Only a new account without migrated records starts with a "Saldo inicial"; the
            # new "Fondo Viaje" receives savings transfers, so it is reconciled.
            "Saldo inicial" if name == "Cuenta USD" else "Ajuste de conciliación",
            CUTOFF,
            f"reconcile:{ids[name]}",
            values[2],
        )
        for name, values in EXPECTED_RECONCILIATION.items()
        if values[2] != 0
    }


def test_legacy_initial_balances_become_opening_adjustments_except_on_cards(
    app: FastAPI, settings: Settings, legacy_path: Path, config_path: Path
) -> None:
    migrate(settings, legacy_path, config_path)
    migrate(settings, legacy_path, config_path)

    with app.state.session_factory() as session:
        rows = session.scalars(
            select(TransactionModel).where(TransactionModel.source_ref.like("opening:%"))
        ).all()
        openings = [
            (row.source_ref, row.kind, row.description, row.occurred_on, row.entries[0].amount)
            for row in rows
        ]
    # Created on 2025-11-01, before its first movement.
    assert openings == [("opening:4", "adjustment", "Saldo inicial", date(2025, 11, 1), 2_000_000)]


def test_balances_and_net_worth_match_the_settings_through_the_services(
    app: FastAPI, settings: Settings, legacy_path: Path, config_path: Path, clock: FrozenClock
) -> None:
    migrate(settings, legacy_path, config_path)

    with app.state.session_factory() as session:
        user = session.scalars(select(UserModel)).one()
        accounts = SqlAlchemyAccountRepository(session).list(user.id, include_archived=True)
        reports = build_report_service(session, clock)
        balances = reports.account_balances(user.id, accounts)
        net_worth = reports.net_worth(user.id)
    assert {a.name: balances[a.id].balance.amount for a in accounts} == REAL_BALANCES
    # USD balances (100 + 25.50) valued at 4,100 COP/USD.
    assert (net_worth.assets, net_worth.liabilities, net_worth.net_worth) == (
        Money(514_455_000, COP),
        Money(-25_000_000, COP),
        Money(489_455_000, COP),
    )
    assert balances[next(a.id for a in accounts if a.name == "Cuenta USD")].balance == Money(
        2_550, USD
    )


def test_reruns_keep_adjustments_and_follow_changes_in_real_balances(
    app: FastAPI, legacy_path: Path, tmp_path: Path, clock: FrozenClock
) -> None:
    config = write_config(tmp_path / "c.json")
    run_service(app, legacy_path, config, clock)

    again = run_service(app, legacy_path, config, clock)
    # Cash now matches its computed balance; the bank balance is higher.
    balances = {"efectivo": "105000", "banco": "4100000"}
    accounts = [
        {**a, "balance": balances[a["key"]]} if a["key"] in balances else a
        for a in BASE_CONFIG["accounts"]
    ]
    changed = write_config(tmp_path / "changed.json", accounts=accounts)
    after_change = run_service(app, legacy_path, changed, clock)

    actions = {item.outcome.spec.key: item.action for item in again.reconciliations}
    assert set(actions.values()) == {AdjustmentAction.UNCHANGED, AdjustmentAction.NOT_NEEDED}
    actions = {item.outcome.spec.key: item.action for item in after_change.reconciliations}
    assert (actions["efectivo"], actions["banco"], actions["tarjeta"]) == (
        AdjustmentAction.REMOVED,
        AdjustmentAction.UPDATED,
        AdjustmentAction.UNCHANGED,
    )
    assert all(item.final == item.real for item in after_change.reconciliations)


def test_archived_accounts_are_reopened_for_new_records_and_archived_again(
    app: FastAPI, settings: Settings, tmp_path: Path, config_path: Path
) -> None:
    extra = [
        (34, "INCOME", None, 6, 5, "Ingreso tardio", 5_000.0, "2026-01-20"),
        (35, "EXPENSE", 6, None, 1, "Gasto tardio", 5_000.0, "2026-01-21"),
    ]
    migrate(settings, build_legacy_database(tmp_path / "a.sqlite"), config_path)

    exit_code = migrate(
        settings,
        build_legacy_database(tmp_path / "b.sqlite", LEGACY_TRANSACTIONS + extra),
        config_path,
    )

    assert exit_code == 0
    with app.state.session_factory() as session:
        account = session.scalars(
            select(AccountModel).where(AccountModel.name == "Cuenta Vieja")
        ).one()
        refs = set(session.scalars(select(TransactionModel.source_ref)))
    assert account.is_archived
    assert {"34", "35"} <= refs


def test_only_zero_balance_accounts_can_be_archived(
    app: FastAPI, legacy_path: Path, tmp_path: Path, clock: FrozenClock
) -> None:
    config = write_config(tmp_path / "c.json", accounts=_with_account("billetera", archive=True))

    with pytest.raises(ConfigError, match="only accounts with a zero balance can be archived"):
        run_service(app, legacy_path, config, clock)
    assert load_config(config).accounts[2].archive


# --- Report ----------------------------------------------------------------------------------


def _report(
    settings: Settings, legacy: Path, config: Path, tmp_path: Path, *extra: str
) -> tuple[Path, str]:
    report = tmp_path / "out" / "report.md"
    report.parent.mkdir()
    assert migrate(settings, legacy, config, *extra, report=report) == 0
    return report, report.read_text(encoding="utf-8")


def test_report_is_private_and_has_every_section(
    app: FastAPI, settings: Settings, legacy_path: Path, config_path: Path, tmp_path: Path
) -> None:
    report, text = _report(settings, legacy_path, config_path, tmp_path, "--dry-run")

    assert stat.S_IMODE(report.stat().st_mode) == 0o600
    assert text.startswith("# Reporte de migración — simulación\n")
    assert "no se escribió nada en la base destino" in text
    for heading in (
        "## Resumen",
        "### Para revisar",
        "## Conteo por regla",
        "## Saldos por cuenta",
        "## Patrimonio",
        "## Ahorros sin destino",
        "## Pagos de deuda",
        "## Recategorizados por título",
        "## Conversiones de moneda",
        "## Overrides por id",
        "## Categorías sin mapeo",
        "## Montos no enteros",
        "## Anomalías",
    ):
        assert f"\n{heading}\n" in text, heading
    assert set(table_counts(app).values()) == {0}


def test_report_shows_balances_decisions_and_anomalies(
    app: FastAPI, settings: Settings, legacy_path: Path, config_path: Path, tmp_path: Path
) -> None:
    _, text = _report(settings, legacy_path, config_path, tmp_path)

    expected_lines = [
        # Summary and review checklist.
        "Control: 33 = 26 + 0 + 7 (cuadra). Cuentas: 8 (8 creadas).",
        "- [ ] 9 [anomalías](#anomalías)",
        "- [ ] 5 [decisiones de ahorros sin destino](#ahorros-sin-destino)",
        "- [ ] 8 [pagos de deuda clasificados por título](#pagos-de-deuda)",
        "- [ ] 5 [ajustes de saldo](#saldos-por-cuenta)",
        # Counts per rule.
        "| Pago de deuda → costo financiero | 4 |",
        "| Excluido por anomalía | 6 |",
        "| Total | 33 |",
        # Balances.
        "| Banco Nuevo | ahorros | $2.728.677,50 | $4.000.000 | $1.271.322,50 "
        "| Ajuste de conciliación (creado) | creada |",
        "| Tarjeta Demo | tarjeta de crédito | -$38.245 | -$250.000 | -$211.755 "
        "| Ajuste de conciliación (creado) | creada |",
        "| Cuenta Vieja | ahorros | $0 | $0 | $0 | no hace falta | creada, archivada |",
        "| Cuenta USD | inversión | US$0 | US$25,50 | US$25,50 | Saldo inicial (creado) "
        "| nueva, creada |",
        "| Efectivo Demo | 2025-11-01 | $20.000 | creado |",
        # Net worth.
        "| $5.144.550 | -$250.000 | $4.894.550 |",
        # Savings without a destination, including the override.
        "| 7 | 2026-01-06 | Ahorro viaje enero | $300.000 | Ahorro sin destino → transferencia "
        "(regla) | Transferencia Banco Nuevo → Fondo Viaje | viaje |",
        "| 9 | 2026-01-06 | Alcancia | $20.000 | Ahorro sin destino → gasto (respaldo) "
        "| Gasto: Otros gastos | — |",
        "| 10 | 2026-01-07 | Ahorro jardin | $500.000 | Override por id "
        "| Gasto: Educación > Colegio y jardín | No era ahorro |",
        # Debt payments.
        "| Pago de deuda → cuota de crédito | Créditos > Vehículo | 1 | $300.000 |",
        "| 15 | 2026-01-10 | Cuota crédito moto | $300.000 | Pago de deuda → cuota de crédito "
        "| Créditos > Vehículo | moto |",
        "| 18 | 2026-01-11 | Pago misterioso | $10.000 | Pago de deuda → sin clasificar "
        "(respaldo) | Otros gastos | — |",
        # Title rules, conversions, overrides.
        "| salario | Ingresos > Salario | 1 |",
        "| 6 | 2026-01-05 | Compra dolares | $410.000 | 4.100 | US$100 |",
        "| 33 | 2026-01-17 | Duplicado | $1.000 | Excluido | Duplicado |",
        # Unmapped categories and non-integer amounts.
        "| Insurance | Otros gastos | 1 |",
        "| 30 | 2026-01-16 | Almuerzo | 12345.5 | $12.345,50 |",
        # Anomalies, excluded and imported.
        "| 29 | TRANSFER | 2026-01-16 | Misma cuenta | $5.000 | Transferencia a la misma cuenta "
        "| Excluido |",
        "| 26 | EXPENSE | 2026-02-15 | Fecha futura | $5.000 | Fecha posterior al corte "
        "| Excluido |",
        "| 22 | INCOME | 2026-01-13 | Reembolso tienda | $30.000 | Sin categoría; Ingreso que "
        "entra a una tarjeta | Ingreso: Ingresos > Otros ingresos |",
    ]
    lines = set(text.splitlines())
    missing = [line for line in expected_lines if line not in lines]
    assert missing == []
    assert "## Cuentas candidatas a archivar" not in text


def test_report_suggests_idle_zero_balance_accounts_for_archiving(
    app: FastAPI, settings: Settings, legacy_path: Path, tmp_path: Path
) -> None:
    config = write_config(tmp_path / "c.json", accounts=_with_account("vieja", archive=False))

    _, text = _report(settings, legacy_path, config, tmp_path)

    assert "## Cuentas candidatas a archivar" in text
    assert "| Cuenta Vieja | 2025-09-02 |" in text.splitlines()


def test_report_inside_the_repository_is_refused(
    app: FastAPI,
    settings: Settings,
    legacy_path: Path,
    config_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    report = PROJECT_ROOT / "migration-report.md"

    exit_code = migrate(settings, legacy_path, config_path, report=report)

    assert exit_code == 1
    assert "write it outside the repository" in capsys.readouterr().err
    assert not report.exists()
    assert set(table_counts(app).values()) == {0}


# --- Funds -----------------------------------------------------------------------------------

# A new archived fund that absorbs legacy pocket contributions and the card payments made
# from them, plus an active fund that starts empty (fictional data).
FUND_ACCOUNTS = [
    *BASE_CONFIG["accounts"],
    {
        "key": "bolsillos",
        "name": "Bolsillos (histórico)",
        "type": "fund",
        "currency": "COP",
        "balance": "0",
        "archive": True,
    },
    {"key": "fondo", "name": "Fondo Nuevo", "type": "fund", "currency": "COP", "balance": "0"},
]
FUND_OVERRIDES = {
    **BASE_CONFIG["overrides"],
    # A card payment without a source account, paid from the pockets.
    "27": {"kind": "transfer", "from_account": "bolsillos", "note": "Pagado desde un bolsillo"},
    # Legacy income into the card that was really a refund.
    "22": {"kind": "refund", "category": "Alimentación > Restaurantes"},
    # A legacy expense that was a balance correction.
    "21": {"kind": "adjustment", "note": "Corrección de saldo"},
}
FUND_SAVINGS = {
    "rules": [
        {"keywords": ["viaje"], "transfer_to": "viaje"},
        {"keywords": ["regalo"], "transfer_to": "bolsillos"},
    ],
}


@pytest.fixture
def fund_config(tmp_path: Path) -> Path:
    return write_config(
        tmp_path / "funds.json",
        accounts=FUND_ACCOUNTS,
        overrides=FUND_OVERRIDES,
        savings=FUND_SAVINGS,
    )


def test_pocket_history_flows_through_an_archived_fund_reconciled_to_zero(
    app: FastAPI, legacy_path: Path, fund_config: Path, clock: FrozenClock
) -> None:
    result = run_service(app, legacy_path, fund_config, clock)

    movements = migrated_movements(app)
    assert movements["8"] == (
        "transfer",
        {"Banco Nuevo": -8_000_000, "Bolsillos (histórico)": 8_000_000},
        None,
    )
    assert movements["27"] == (
        "transfer",
        {"Bolsillos (histórico)": -900_000, "Tarjeta Demo": 900_000},
        None,
    )
    assert movements["22"] == (
        "refund",
        {"Tarjeta Demo": 3_000_000},
        "Alimentación > Restaurantes",
    )
    assert movements["21"] == ("adjustment", {"Efectivo Demo": -1_500_000}, None)
    reconciled = {item.outcome.spec.key: item for item in result.reconciliations}
    pockets, fund = reconciled["bolsillos"], reconciled["fondo"]
    assert (pockets.computed.amount, pockets.adjustment.amount, pockets.final.amount) == (
        7_100_000,
        -7_100_000,
        0,
    )
    assert (pockets.description, pockets.archived) == ("Ajuste de conciliación", True)
    assert (fund.computed.amount, fund.action, fund.archived) == (
        0,
        AdjustmentAction.NOT_NEEDED,
        False,
    )
    with app.state.session_factory() as session:
        types = {
            row.name: (row.type, row.is_archived) for row in session.scalars(select(AccountModel))
        }
    assert types["Bolsillos (histórico)"] == ("fund", True)
    assert types["Fondo Nuevo"] == ("fund", False)


def test_a_fund_migration_rerun_changes_nothing(
    app: FastAPI, legacy_path: Path, fund_config: Path, clock: FrozenClock
) -> None:
    run_service(app, legacy_path, fund_config, clock)
    first = table_counts(app)

    again = run_service(app, legacy_path, fund_config, clock)

    assert table_counts(app) == first
    actions = {item.action for item in again.reconciliations}
    assert actions <= {AdjustmentAction.UNCHANGED, AdjustmentAction.NOT_NEEDED}
    assert all(item.final == item.real for item in again.reconciliations)
    assert next(i for i in again.reconciliations if i.outcome.spec.key == "bolsillos").archived


def test_report_labels_fund_accounts(
    app: FastAPI, settings: Settings, legacy_path: Path, fund_config: Path, tmp_path: Path
) -> None:
    _, text = _report(settings, legacy_path, fund_config, tmp_path)

    lines = set(text.splitlines())
    assert (
        "| Bolsillos (histórico) | fondo | $71.000 | $0 | -$71.000 "
        "| Ajuste de conciliación (creado) | nueva, creada, archivada |"
    ) in lines
    assert "| Fondo Nuevo | fondo | $0 | $0 | $0 | no hace falta | nueva, creada |" in lines
    # A new empty fund is deliberate, so it is not suggested for archiving.
    assert "## Cuentas candidatas a archivar" not in text
