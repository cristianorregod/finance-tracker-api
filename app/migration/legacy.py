"""Read-only access to the legacy database (a local SQLite file).

The legacy schema has a single user (no ``user_id`` columns), stores amounts as floats in COP
and describes a movement with ``type`` plus optional ``from_account_id`` / ``to_account_id``.
"""

import sqlite3
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from app.migration.errors import LegacySourceError

# Tables that are deliberately not migrated (redesigned in Phase 5); only counted.
SKIPPED_TABLES = ("budgets", "budget_cycles", "recurring_expenses")


@dataclass(frozen=True, slots=True)
class LegacyUser:
    id: int
    name: str
    email: str
    password_hash: str
    role: str


@dataclass(frozen=True, slots=True)
class LegacyAccount:
    id: int
    name: str
    account_type: str
    # Opening balance; on credit cards, the credit limit.
    initial_balance: float
    created_on: date | None


@dataclass(frozen=True, slots=True)
class LegacyTransaction:
    id: int
    type: str
    from_account_id: int | None
    to_account_id: int | None
    category_id: int | None
    title: str
    description: str | None
    amount: float
    # None when the stored value is not a valid date.
    occurred_on: date | None


@dataclass(frozen=True, slots=True)
class LegacyData:
    users: tuple[LegacyUser, ...]
    accounts: tuple[LegacyAccount, ...]
    # Category names by id.
    categories: dict[int, str]
    transactions: tuple[LegacyTransaction, ...]
    # Row counts of the tables that are not migrated.
    skipped_tables: dict[str, int]


def _parse_date(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def connect_read_only(path: Path) -> sqlite3.Connection:
    """Open the SQLite file with ``mode=ro``: any write attempt fails."""
    if not path.is_file():
        raise LegacySourceError(f"Legacy database not found: {path}")
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)


def read_legacy(path: Path) -> LegacyData:
    connection = connect_read_only(path)
    connection.row_factory = sqlite3.Row
    try:
        users = tuple(
            LegacyUser(
                id=row["id"],
                name=row["name"],
                email=row["email"],
                password_hash=row["password"],
                role=row["role"],
            )
            for row in connection.execute(
                "SELECT id, name, email, password, role FROM users ORDER BY id"
            )
        )
        accounts = tuple(
            LegacyAccount(
                id=row["id"],
                name=row["name"],
                account_type=row["account_type"],
                initial_balance=float(row["initial_balance"] or 0),
                created_on=_parse_date(row["created_at"]),
            )
            for row in connection.execute(
                "SELECT id, name, account_type, initial_balance, created_at FROM accounts "
                "ORDER BY id"
            )
        )
        categories = {
            row["id"]: row["name"]
            for row in connection.execute("SELECT id, name FROM categories ORDER BY id")
        }
        transactions = tuple(
            LegacyTransaction(
                id=row["id"],
                type=row["type"],
                from_account_id=row["from_account_id"],
                to_account_id=row["to_account_id"],
                category_id=row["category_id"],
                title=row["title"] or "",
                description=row["description"],
                amount=float(row["amount"]),
                occurred_on=_parse_date(row["transaction_date"]),
            )
            for row in connection.execute(
                "SELECT id, type, from_account_id, to_account_id, category_id, title, "
                "description, amount, transaction_date FROM transactions "
                "ORDER BY transaction_date, id"
            )
        )
        existing = {
            row["name"]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        skipped_tables = {
            table: connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            for table in SKIPPED_TABLES
            if table in existing
        }
    except sqlite3.DatabaseError as exc:
        raise LegacySourceError(f"Could not read the legacy database: {exc}") from exc
    finally:
        connection.close()
    return LegacyData(
        users=users,
        accounts=accounts,
        categories=categories,
        transactions=transactions,
        skipped_tables=skipped_tables,
    )
