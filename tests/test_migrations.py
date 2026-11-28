from pathlib import Path

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import inspect

from app.core.config import Settings
from app.core.db import Base, create_db_engine
from tests.support import build_settings

PROJECT_ROOT = Path(__file__).resolve().parent.parent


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
            assert set(inspect(connection).get_table_names()) >= {"users", "refresh_tokens"}

        command.downgrade(config, "base")

        with engine.connect() as connection:
            remaining = set(inspect(connection).get_table_names()) - {"alembic_version"}
            assert remaining == set()
    finally:
        engine.dispose()
