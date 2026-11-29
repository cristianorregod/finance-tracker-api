from pathlib import Path

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import inspect, text

from app.core.config import Settings
from app.core.db import Base, create_db_engine
from tests.support import build_settings

PROJECT_ROOT = Path(__file__).resolve().parent.parent
IDENTITY_REVISION = "09a60270aa18"
CURRENCIES_REVISION = "d87584a7bb39"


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
