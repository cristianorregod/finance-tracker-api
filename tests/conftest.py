"""Shared fixtures. Every test runs against its own temporary SQLite file."""

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import update

from app.categories.infrastructure import SqlAlchemyCategoryRepository
from app.categories.service import DefaultCategoriesProvisioner
from app.core import security
from app.core.config import Settings
from app.core.db import Base
from app.identity.domain import Role, User
from app.identity.infrastructure import SqlAlchemyUserRepository, UserModel
from app.identity.service import UserService
from app.main import create_app
from tests.support import DEFAULT_PASSWORD, FROZEN_NOW, FrozenClock, auth_headers, build_settings


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests independent from the developer's shell configuration."""
    for field_name in Settings.model_fields:
        monkeypatch.delenv(field_name.upper(), raising=False)
    for legacy_name in ("TURSO_DATABASE_URL", "TURSO_AUTH_TOKEN"):
        monkeypatch.delenv(legacy_name, raising=False)


@pytest.fixture(autouse=True)
def fast_password_hashing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(security, "BCRYPT_ROUNDS", 4)


@pytest.fixture
def database_path(tmp_path: Path) -> Path:
    return tmp_path / "test.db"


@pytest.fixture
def settings(database_path: Path) -> Settings:
    return build_settings(database_url=f"sqlite:///{database_path}")


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(FROZEN_NOW)


@pytest.fixture
def app(settings: Settings, clock: FrozenClock) -> Iterator[FastAPI]:
    application = create_app(settings, clock=clock)
    Base.metadata.create_all(application.state.engine)
    yield application
    application.state.engine.dispose()


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def create_user(app: FastAPI, settings: Settings, clock: FrozenClock) -> Callable[..., User]:
    """Create a user through the domain service (the same path the API and CLI use)."""

    def _create_user(
        email: str = "user@example.com",
        *,
        password: str = DEFAULT_PASSWORD,
        name: str = "Test User",
        role: Role = Role.USER,
        timezone: str | None = None,
        is_active: bool = True,
    ) -> User:
        with app.state.session_factory() as session:
            service = UserService(
                users=SqlAlchemyUserRepository(session),
                clock=clock,
                default_timezone=settings.default_timezone,
                provisioner=DefaultCategoriesProvisioner(
                    categories=SqlAlchemyCategoryRepository(session), clock=clock
                ),
            )
            user = service.create_user(
                email=email, name=name, password=password, role=role, timezone=timezone
            )
            if not is_active:
                session.execute(
                    update(UserModel).where(UserModel.id == user.id).values(is_active=False)
                )
            session.commit()
        return user

    return _create_user


@pytest.fixture
def user_headers(client: TestClient, create_user: Callable[..., User]) -> dict[str, str]:
    """Authorization header of a regular user, ``user@example.com``."""
    create_user("user@example.com")
    return auth_headers(client, "user@example.com")


@pytest.fixture
def admin_headers(client: TestClient, create_user: Callable[..., User]) -> dict[str, str]:
    """Authorization header of an administrator, ``admin@example.com``."""
    create_user("admin@example.com", role=Role.ADMIN)
    return auth_headers(client, "admin@example.com")
