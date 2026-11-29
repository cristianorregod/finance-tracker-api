"""Test helpers shared by the test modules (fixtures live in conftest.py)."""

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.currencies.domain import ExchangeRateSourceError, TrmQuote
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


def create_account(client: TestClient, headers: dict[str, str], **fields: Any) -> dict[str, Any]:
    """Create an account through the API (a COP checking account unless overridden)."""
    payload = {"name": "Checking", "type": "checking", "currency": "COP", **fields}
    response = client.post("/v1/accounts", json=payload, headers=headers)
    assert response.status_code == 201, response.text
    return cast(dict[str, Any], response.json())


def create_transaction(
    client: TestClient, headers: dict[str, str], **fields: Any
) -> dict[str, Any]:
    payload = {"description": "Test movement", "occurred_on": "2026-01-10", **fields}
    response = client.post("/v1/transactions", json=payload, headers=headers)
    assert response.status_code == 201, response.text
    return cast(dict[str, Any], response.json())


def category_id(
    client: TestClient, headers: dict[str, str], group: str, child: str | None = None
) -> int:
    """Id of a default category, e.g. ``category_id(c, h, "Alimentación", "Mercado")``."""
    tree = client.get("/v1/categories", headers=headers).json()
    node = next(item for item in tree if item["name"] == group)
    if child is not None:
        node = next(item for item in node["children"] if item["name"] == child)
    return cast(int, node["id"])


class FakeTrmSource:
    """``TrmSource`` returning canned quotes (or failing) without touching the network."""

    def __init__(self, quotes: list[TrmQuote] | None = None, error: str | None = None) -> None:
        self.quotes = quotes or []
        self.error = error
        self.requests: list[tuple[date, date]] = []

    def fetch(self, start: date, end: date) -> list[TrmQuote]:
        self.requests.append((start, end))
        if self.error is not None:
            raise ExchangeRateSourceError(self.error)
        return self.quotes


def trm_quote(valid_from: str, valid_to: str, rate: str) -> TrmQuote:
    return TrmQuote(date.fromisoformat(valid_from), date.fromisoformat(valid_to), Decimal(rate))
