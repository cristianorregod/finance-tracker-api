"""Synthetic legacy database and settings for the migration tests (fictional data only)."""

import copy
import json
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import cli
from app.accounts.infrastructure import AccountModel
from app.categories.infrastructure import CategoryModel
from app.core.config import Settings
from app.currencies.infrastructure import ExchangeRateModel, SqlAlchemyExchangeRateRepository
from app.currencies.service import TrmSyncService
from app.identity.infrastructure import UserModel
from app.migration.config import load_config
from app.migration.infrastructure import build_migration_service
from app.migration.legacy import read_legacy
from app.migration.service import MigrationResult
from app.transactions.infrastructure import TransactionModel
from tests.support import FakeTrmSource, FrozenClock, trm_quote

LEGACY_SCHEMA = """
CREATE TABLE users (
    id INTEGER PRIMARY KEY, name VARCHAR NOT NULL, email VARCHAR NOT NULL,
    password VARCHAR NOT NULL, role VARCHAR NOT NULL,
    created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL
);
CREATE TABLE accounts (
    id INTEGER PRIMARY KEY, name VARCHAR NOT NULL, initial_balance FLOAT NOT NULL,
    current_balance FLOAT, account_type VARCHAR NOT NULL, icon VARCHAR,
    last_transaction_date DATETIME, created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL
);
CREATE TABLE categories (
    id INTEGER PRIMARY KEY, name VARCHAR NOT NULL, description VARCHAR, icon VARCHAR
);
CREATE TABLE budgets (
    id INTEGER PRIMARY KEY, name VARCHAR NOT NULL, amount FLOAT NOT NULL
);
CREATE TABLE budget_cycles (
    id INTEGER PRIMARY KEY, budget_id INTEGER NOT NULL, limit_amount FLOAT NOT NULL
);
CREATE TABLE recurring_expenses (
    id INTEGER PRIMARY KEY, name VARCHAR NOT NULL, amount FLOAT NOT NULL
);
CREATE TABLE transactions (
    id INTEGER PRIMARY KEY, from_account_id INTEGER, to_account_id INTEGER, budget_id INTEGER,
    type VARCHAR NOT NULL, category_id INTEGER, description VARCHAR, title VARCHAR NOT NULL,
    amount FLOAT NOT NULL, transaction_date DATE NOT NULL, icon VARCHAR,
    created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL
);
"""

# Not a real hash of anything: only its shape matters (the migration copies it as-is).
LEGACY_PASSWORD_HASH = "$2b$12$" + "a" * 53

# (id, name, type, initial balance): a card's initial balance was its credit limit.
LEGACY_ACCOUNTS = [
    (1, "Banco Demo", "Ahorros", 0.0),
    (2, "Tarjeta Demo", "Tarjeta de credito", 3_000_000.0),
    (3, "Billetera Demo", "Billetera Digital", 0.0),
    (4, "Efectivo Demo", "Efectivo", 20_000.0),
    (5, "Broker Demo", "Inversiones", 0.0),
    (6, "Cuenta Vieja", "Ahorros", 0.0),
]

LEGACY_CATEGORIES = [
    (1, "Groceries"),
    (2, "Dining Out"),
    (3, "Debt Payments"),
    (4, "Savings"),
    (5, "Earnings"),
    (6, "Insurance"),
    (8, "Hobbies"),
]

# (id, type, from, to, category, title, amount, date)
LEGACY_TRANSACTIONS: list[tuple[Any, ...]] = [
    (1, "INCOME", None, 1, 5, "Salario enero", 5_000_000.0, "2026-01-02"),
    (2, "EXPENSE", 2, None, 1, "Mercado semana", 200_000.0, "2026-01-03"),
    (3, "EXPENSE", 1, 2, 3, "Pago tarjeta", 150_000.0, "2026-01-04"),
    (4, "EXPENSE", 1, 4, None, "Retiro cajero", 100_000.0, "2026-01-04"),
    (5, "TRANSFER", 1, 3, None, "Recarga billetera", 50_000.0, "2026-01-05"),
    (6, "SAVING", 1, 5, 4, "Compra dolares", 410_000.0, "2026-01-05"),
    (7, "SAVING", 1, None, 4, "Ahorro viaje enero", 300_000.0, "2026-01-06"),
    (8, "SAVING", 1, None, 4, "Fondo regalos", 80_000.0, "2026-01-06"),
    (9, "SAVING", 1, None, 4, "Alcancia", 20_000.0, "2026-01-06"),
    (10, "SAVING", 1, None, 4, "Ahorro jardin", 500_000.0, "2026-01-07"),
    (11, "EXPENSE", 2, None, 3, "Intereses tarjeta", 12_345.0, "2026-01-08"),
    (12, "EXPENSE", 2, None, 3, "Seguro deudor tarjeta", 5_900.0, "2026-01-08"),
    (13, "EXPENSE", 1, None, 3, "Cuota de manejo", 7_450.0, "2026-01-09"),
    (14, "EXPENSE", 1, None, 3, "4x1000 compra", 1_527.0, "2026-01-09"),
    (15, "EXPENSE", 1, None, 3, "Cuota crédito moto", 300_000.0, "2026-01-10"),
    (16, "EXPENSE", 1, None, 3, "Abono credito libre", 200_000.0, "2026-01-10"),
    (17, "EXPENSE", 1, None, 3, "Impuesto predial", 90_000.0, "2026-01-11"),
    (18, "EXPENSE", 1, None, 3, "Pago misterioso", 10_000.0, "2026-01-11"),
    (19, "EXPENSE", 1, None, 6, "Seguro hogar", 40_000.0, "2026-01-12"),
    (20, "EXPENSE", 1, None, 4, "Ahorro viaje extra", 100_000.0, "2026-01-12"),
    (21, "EXPENSE", 4, None, None, "Gasto sin categoria", 15_000.0, "2026-01-13"),
    (22, "INCOME", None, 2, None, "Reembolso tienda", 30_000.0, "2026-01-13"),
    (23, "INCOME", None, 1, 8, "Bono", 100_000.0, "2026-01-14"),
    (24, "EXPENSE", 1, None, 1, "Monto cero", 0.0, "2026-01-14"),
    (25, "EXPENSE", 1, None, 1, "Monto negativo", -5_000.0, "2026-01-14"),
    (26, "EXPENSE", 1, None, 1, "Fecha futura", 5_000.0, "2026-02-15"),
    (27, "EXPENSE", None, 2, 3, "Intereses sin origen", 9_000.0, "2026-01-15"),
    (28, "TRANSFER", 1, None, None, "Ajuste saldo", 1_000.0, "2026-01-15"),
    (29, "TRANSFER", 3, 3, None, "Misma cuenta", 5_000.0, "2026-01-16"),
    (30, "EXPENSE", 1, None, 2, "Almuerzo", 12_345.5, "2026-01-16"),
    (31, "INCOME", None, 6, 5, "Ingreso viejo", 10_000.0, "2025-09-01"),
    (32, "EXPENSE", 6, None, 1, "Gasto viejo", 10_000.0, "2025-09-02"),
    (33, "EXPENSE", 1, None, 1, "Duplicado", 1_000.0, "2026-01-17"),
]

LEGACY_DESCRIPTIONS = {2: "nota de prueba"}

TRM_QUOTES = [trm_quote("2025-11-01", "2026-03-31", "4100")]

BASE_CONFIG: dict[str, Any] = {
    "version": 1,
    "cutoff_date": "2026-01-31",
    "accounts": [
        {
            "key": "banco",
            "legacy_id": 1,
            "name": "Banco Nuevo",
            "currency": "COP",
            "balance": "4000000",
        },
        {
            "key": "tarjeta",
            "legacy_id": 2,
            "currency": "COP",
            "debt": "250000",
            "credit_limit": "3000000",
            "statement_day": 20,
            "payment_due_day": 5,
        },
        {"key": "billetera", "legacy_id": 3, "currency": "COP", "balance": "50000"},
        {"key": "efectivo", "legacy_id": 4, "currency": "COP", "balance": "80000"},
        {"key": "broker", "legacy_id": 5, "currency": "USD", "balance": "100"},
        {"key": "vieja", "legacy_id": 6, "currency": "COP", "balance": "0", "archive": True},
        {
            "key": "viaje",
            "name": "Fondo Viaje",
            "type": "savings",
            "currency": "COP",
            "balance": "500000",
        },
        {
            "key": "usd",
            "name": "Cuenta USD",
            "type": "investment",
            "currency": "USD",
            "balance": "25.50",
        },
    ],
    "category_rules": [
        {"keywords": ["salario"], "category": "Ingresos > Salario"},
        {"keywords": ["impuesto"], "category": "Impuestos"},
    ],
    "savings": {
        "rules": [
            {"keywords": ["viaje"], "transfer_to": "viaje"},
            {"keywords": ["regalo"], "category": "Regalos y donaciones"},
        ],
    },
    "debt_payments": {
        "loan_rules": [{"keywords": ["moto"], "category": "Créditos > Vehículo"}],
    },
    "overrides": {
        "10": {
            "kind": "expense",
            "category": "Educación > Colegio y jardín",
            "note": "No era ahorro",
        },
        "33": {"kind": "skip", "note": "Duplicado"},
    },
    "notes": ["ignored"],
}


def build_legacy_database(path: Path, transactions: list[tuple[Any, ...]] | None = None) -> Path:
    stamp = "2025-11-01 00:00:00"
    with sqlite3.connect(path) as connection:
        connection.executescript(LEGACY_SCHEMA)
        connection.execute(
            "INSERT INTO users VALUES (1, 'Demo Owner', 'Owner@Example.com', ?, 'ADMIN', ?, ?)",
            (LEGACY_PASSWORD_HASH, stamp, stamp),
        )
        connection.executemany(
            "INSERT INTO accounts (id, name, account_type, initial_balance, created_at, "
            "updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            [(*account, stamp, stamp) for account in LEGACY_ACCOUNTS],
        )
        connection.executemany("INSERT INTO categories (id, name) VALUES (?, ?)", LEGACY_CATEGORIES)
        connection.executemany(
            "INSERT INTO budgets VALUES (?, ?, ?)", [(1, "Hogar", 1.0), (2, "Comida", 2.0)]
        )
        connection.execute("INSERT INTO budget_cycles VALUES (1, 1, 1.0)")
        connection.executemany(
            "INSERT INTO transactions (id, type, from_account_id, to_account_id, category_id, "
            "title, amount, transaction_date, description, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (*row, LEGACY_DESCRIPTIONS.get(row[0]), stamp, stamp)
                for row in (LEGACY_TRANSACTIONS if transactions is None else transactions)
            ],
        )
    connection.close()
    return path


def write_config(path: Path, **changes: Any) -> Path:
    config = copy.deepcopy(BASE_CONFIG)
    config.update(changes)
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def migrate(
    settings: Settings,
    legacy: Path,
    config: Path,
    *extra: str,
    source: FakeTrmSource | None = None,
    report: Path | None = None,
) -> int:
    """Run the CLI command; the report goes next to the legacy file unless given."""
    report = report or legacy.parent / "report.md"
    return cli.main(
        [
            "migrate-legacy",
            "--source",
            str(legacy),
            "--config",
            str(config),
            "--report",
            str(report),
            *extra,
        ],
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
    """Movements imported from legacy records (opening and reconciliation adjustments, whose
    source refs have a prefix, are left out)."""
    with app.state.session_factory() as session:
        paths = category_paths(session)
        accounts = {row.id: row.name for row in session.scalars(select(AccountModel))}
        rows = session.scalars(
            select(TransactionModel).where(
                TransactionModel.source == "migration",
                TransactionModel.source_ref.not_like("%:%"),
            )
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
