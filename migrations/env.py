"""Alembic environment: targets the database configured in the application settings."""

from logging.config import fileConfig

from alembic import context

# Importing the infrastructure modules registers their tables on Base.metadata.
import app.accounts.infrastructure  # noqa: F401
import app.budgets.infrastructure  # noqa: F401
import app.categories.infrastructure  # noqa: F401
import app.currencies.infrastructure  # noqa: F401
import app.funds.infrastructure  # noqa: F401
import app.goals.infrastructure  # noqa: F401
import app.identity.infrastructure  # noqa: F401
import app.loans.infrastructure  # noqa: F401
import app.quick_entries.infrastructure  # noqa: F401
import app.recurrences.infrastructure  # noqa: F401
import app.transactions.infrastructure  # noqa: F401
from app.core.config import Settings, get_settings
from app.core.db import Base, create_db_engine

config = context.config

# Callers (e.g. tests) can pass explicit settings and skip logging setup via attributes.
if config.config_file_name is not None and config.attributes.get("configure_logging", True):
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _settings() -> Settings:
    settings = config.attributes.get("settings")
    return settings if isinstance(settings, Settings) else get_settings()


def run_migrations_offline() -> None:
    context.configure(
        url=_settings().sqlalchemy_database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    # Foreign key enforcement stays off: SQLite batch migrations recreate tables, and with
    # enforcement on, dropping a referenced table would cascade or fail.
    engine = create_db_engine(_settings(), enforce_foreign_keys=False, use_null_pool=True)
    try:
        with engine.connect() as connection:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                render_as_batch=True,
                compare_type=True,
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
