from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import Connection, inspect, text
from sqlalchemy.exc import IntegrityError

from app.accounts.domain import AccountType
from app.core.config import Settings
from app.core.db import Base, create_db_engine
from tests.support import build_settings

PROJECT_ROOT = Path(__file__).resolve().parent.parent
IDENTITY_REVISION = "09a60270aa18"
CURRENCIES_REVISION = "d87584a7bb39"
TRANSACTIONS_REVISION = "71a045d6dfc5"
API_KEYS_REVISION = "c0ad319ddc77"
LOANS_REVISION = "3514ef070f4e"


def _alembic_config(settings: Settings) -> Config:
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["settings"] = settings
    config.attributes["configure_logging"] = False
    return config


def test_migrations_match_models_and_downgrade_cleanly(tmp_path: Path) -> None:
    settings = build_settings(database_url=f"sqlite:///{tmp_path / 'migrations.db'}")
    config = _alembic_config(settings)
    engine = create_db_engine(settings)

    try:
        command.upgrade(config, "head")

        with engine.connect() as connection:
            context = MigrationContext.configure(
                connection, opts={"compare_type": True, "render_as_batch": True}
            )
            assert compare_metadata(context, Base.metadata) == []
            assert set(inspect(connection).get_table_names()) >= {
                "users",
                "refresh_tokens",
                "exchange_rates",
                "accounts",
                "categories",
                "transactions",
                "transaction_entries",
                "api_keys",
                "idempotency_keys",
                "budget_settings",
                "budget_periods",
                "budget_lines",
                "fund_categories",
                "goals",
                "loans",
                "recurrences",
                "recurrence_occurrences",
            }

        command.downgrade(config, "base")

        with engine.connect() as connection:
            remaining = set(inspect(connection).get_table_names()) - {"alembic_version"}
            assert remaining == set()
    finally:
        engine.dispose()


def test_existing_users_get_cop_as_base_currency(tmp_path: Path) -> None:
    settings = build_settings(database_url=f"sqlite:///{tmp_path / 'migrations.db'}")
    config = _alembic_config(settings)
    engine = create_db_engine(settings)

    try:
        command.upgrade(config, IDENTITY_REVISION)
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO users (email, name, password_hash, role, timezone, is_active, "
                    "created_at, updated_at) VALUES ('old@example.com', 'Old', 'x', 'USER', "
                    "'America/Bogota', 1, '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
                )
            )

        command.upgrade(config, CURRENCIES_REVISION)

        with engine.connect() as connection:
            base_currency = connection.scalar(
                text("SELECT base_currency FROM users WHERE email = 'old@example.com'")
            )
        assert base_currency == "COP"
    finally:
        engine.dispose()


def _insert_account(connection: Connection, name: str, account_type: str) -> None:
    connection.execute(
        text(
            "INSERT INTO accounts (user_id, name, normalized_name, type, currency, "
            "include_in_net_worth, is_archived, sort_order, created_at, updated_at) "
            "VALUES (1, :name, :name, :type, 'COP', 1, 0, 0, '2026-01-01 00:00:00', "
            "'2026-01-01 00:00:00')"
        ),
        {"name": name, "type": account_type},
    )


def test_fund_type_is_accepted_after_upgrading_and_keeps_existing_data(tmp_path: Path) -> None:
    settings = build_settings(database_url=f"sqlite:///{tmp_path / 'migrations.db'}")
    config = _alembic_config(settings)
    engine = create_db_engine(settings)

    try:
        command.upgrade(config, TRANSACTIONS_REVISION)
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO users (email, name, password_hash, role, timezone, is_active, "
                    "base_currency, created_at, updated_at) VALUES ('old@example.com', 'Old', "
                    "'x', 'USER', 'America/Bogota', 1, 'COP', '2026-01-01 00:00:00', "
                    "'2026-01-01 00:00:00')"
                )
            )
            _insert_account(connection, "existing", "checking")
        with pytest.raises(IntegrityError), engine.begin() as connection:
            _insert_account(connection, "too early", "fund")

        command.upgrade(config, "head")

        with engine.begin() as connection:
            for account_type in AccountType:
                _insert_account(connection, f"new {account_type}", account_type.value)
            names = connection.scalars(text("SELECT name FROM accounts ORDER BY id")).all()
        assert names == ["existing", *(f"new {account_type}" for account_type in AccountType)]
        with pytest.raises(IntegrityError), engine.begin() as connection:
            _insert_account(connection, "unknown", "loan")
    finally:
        engine.dispose()


def test_existing_accounts_start_without_aliases(tmp_path: Path) -> None:
    settings = build_settings(database_url=f"sqlite:///{tmp_path / 'migrations.db'}")
    config = _alembic_config(settings)
    engine = create_db_engine(settings)

    try:
        command.upgrade(config, API_KEYS_REVISION)
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO users (email, name, password_hash, role, timezone, is_active, "
                    "base_currency, created_at, updated_at) VALUES ('old@example.com', 'Old', "
                    "'x', 'USER', 'America/Bogota', 1, 'COP', '2026-01-01 00:00:00', "
                    "'2026-01-01 00:00:00')"
                )
            )
            _insert_account(connection, "existing", "checking")

        command.upgrade(config, "head")

        with engine.connect() as connection:
            aliases = connection.scalar(text("SELECT aliases FROM accounts"))
        assert aliases == "[]"
    finally:
        engine.dispose()


def _insert_transaction(connection: Connection, source: str) -> None:
    connection.execute(
        text(
            "INSERT INTO transactions (user_id, kind, occurred_on, description, source, "
            "created_at, updated_at) VALUES (1, 'adjustment', '2026-11-30', 'x', :source, "
            "'2026-11-30 00:00:00', '2026-11-30 00:00:00')"
        ),
        {"source": source},
    )


def test_recurrence_source_is_accepted_after_upgrading(tmp_path: Path) -> None:
    settings = build_settings(database_url=f"sqlite:///{tmp_path / 'migrations.db'}")
    config = _alembic_config(settings)
    engine = create_db_engine(settings)

    try:
        command.upgrade(config, LOANS_REVISION)
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO users (email, name, password_hash, role, timezone, is_active, "
                    "base_currency, created_at, updated_at) VALUES ('old@example.com', 'Old', "
                    "'x', 'USER', 'America/Bogota', 1, 'COP', '2026-01-01 00:00:00', "
                    "'2026-01-01 00:00:00')"
                )
            )
            _insert_transaction(connection, "manual")
        with pytest.raises(IntegrityError), engine.begin() as connection:
            _insert_transaction(connection, "recurrence")

        command.upgrade(config, "head")

        with engine.begin() as connection:
            _insert_transaction(connection, "recurrence")
            sources = connection.scalars(text("SELECT source FROM transactions ORDER BY id")).all()
        assert sources == ["manual", "recurrence"]
    finally:
        engine.dispose()
