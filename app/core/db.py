"""Database plumbing: declarative base, engine/session factories and the session dependency."""

from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import Depends, Request
from sqlalchemy import DateTime, Engine, MetaData, String, create_engine, event
from sqlalchemy.engine import Dialect, make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import NullPool
from sqlalchemy.types import TypeDecorator

from app.core.config import Settings

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class UTCDateTime(TypeDecorator[datetime]):
    """Stores timezone-aware datetimes as naive UTC and returns them as aware UTC.

    Naive datetimes are rejected so a local time can never be persisted by accident.
    """

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("UTCDateTime only accepts timezone-aware datetimes")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class DecimalString(TypeDecorator[Decimal]):
    """Stores exact decimals as text and returns them as ``Decimal``.

    SQLite has no exact numeric type: NUMERIC columns go through floats and can lose digits.
    """

    impl = String
    cache_ok = True

    def process_bind_param(self, value: Decimal | None, dialect: Dialect) -> str | None:
        if value is None:
            return None
        if not value.is_finite():
            raise ValueError("DecimalString only accepts finite decimals")
        return format(value, "f")

    def process_result_value(self, value: str | None, dialect: Dialect) -> Decimal | None:
        return Decimal(value) if value is not None else None


def _enable_sqlite_foreign_keys(dbapi_connection: Any, _connection_record: Any) -> None:
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()


def create_db_engine(
    settings: Settings,
    *,
    enforce_foreign_keys: bool = True,
    use_null_pool: bool = False,
) -> Engine:
    """Build an engine from settings.

    SQLite (and libSQL/Turso) does not enforce foreign keys unless asked to on every
    connection, so a connect listener turns enforcement on. Migrations disable it because
    Alembic batch mode recreates tables and must not cascade deletes while doing so.
    """
    url = settings.sqlalchemy_database_url
    is_sqlite = make_url(url).get_backend_name() == "sqlite"
    connect_args = dict(settings.database_connect_args)
    if is_sqlite:
        connect_args.setdefault("check_same_thread", False)

    engine_options: dict[str, Any] = {"echo": settings.sql_echo, "connect_args": connect_args}
    if use_null_pool:
        engine_options["poolclass"] = NullPool
    engine = create_engine(url, **engine_options)

    if is_sqlite and enforce_foreign_keys:
        event.listen(engine, "connect", _enable_sqlite_foreign_keys)
    return engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)


def get_session(request: Request) -> Iterator[Session]:
    """Yield a request-scoped session: commit on success, roll back on error, always close."""
    session_factory: sessionmaker[Session] = request.app.state.session_factory
    session = session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


# scope="function" runs the commit right after the endpoint returns and *before* the
# response is sent, so a failed commit becomes an error response instead of a silent loss.
SessionDep = Annotated[Session, Depends(get_session, scope="function")]
