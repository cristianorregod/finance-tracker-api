"""Test helpers shared by the test modules (fixtures live in conftest.py)."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.identity.domain import User

TEST_JWT_SECRET = "test-secret-0123456789-abcdefghijklmnopqrstuvwxyz"  # 48 characters
DEFAULT_PASSWORD = "correct-horse-battery"
FROZEN_NOW = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)

# Signature of the `create_user` fixture.
UserFactory = Callable[..., User]


class FrozenClock:
    """Deterministic clock: time only moves when a test calls ``advance``."""

    def __init__(self, now: datetime) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta | None = None, **kwargs: float) -> None:
        self._now += delta if delta is not None else timedelta(**kwargs)


def build_settings(**overrides: Any) -> Settings:
    """Settings for tests; never reads a .env file."""
    values: dict[str, Any] = {"app_env": "test", "auth_jwt_secret": TEST_JWT_SECRET}
    values.update(overrides)
    return Settings(_env_file=None, **values)


def login(client: TestClient, email: str, password: str = DEFAULT_PASSWORD) -> dict[str, Any]:
    response = client.post("/v1/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    return response.json()


def bearer(access_token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {access_token}"}


def auth_headers(
    client: TestClient, email: str, password: str = DEFAULT_PASSWORD
) -> dict[str, str]:
    """Log in and return the Authorization header for the new access token."""
    return bearer(login(client, email, password)["access_token"])
