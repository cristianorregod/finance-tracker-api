import hashlib
import re
import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from tests.support import (
    FrozenClock,
    UserFactory,
    auth_headers,
    bearer,
    build_settings,
    category_id,
    create_account,
    create_transaction,
)

KEY_PATTERN = re.compile(r"^ftk_[a-z0-9]{8}_[A-Za-z0-9_-]{43}$")


def _create_key(
    client: TestClient, headers: dict[str, str], *scopes: str, **fields: Any
) -> dict[str, Any]:
    payload = {"name": "Atajos de iPhone", "scopes": list(scopes), **fields}
    response = client.post("/v1/api-keys", json=payload, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def _key_headers(created: dict[str, Any]) -> dict[str, str]:
    return bearer(created["key"])


def _list_keys(client: TestClient, headers: dict[str, str]) -> list[dict[str, Any]]:
    response = client.get("/v1/api-keys", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_creating_a_key_returns_the_plaintext_once(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    response = client.post(
        "/v1/api-keys",
        json={"name": "  Atajos  ", "scopes": ["transactions:write", "transactions:write"]},
        headers=user_headers,
    )

    assert response.status_code == 201, response.text
    assert response.headers["cache-control"] == "no-store"
    created = response.json()
    assert KEY_PATTERN.match(created["key"])
    assert created["prefix"] == created["key"][:12]
    assert created["name"] == "Atajos"
    assert created["scopes"] == ["transactions:write"]
    assert created["expires_at"] is None
    assert created["last_used_at"] is None

    (listed,) = _list_keys(client, user_headers)
    assert "key" not in listed
    assert listed["id"] == created["id"]
    assert listed["prefix"] == created["prefix"]


def test_only_the_hash_of_a_key_is_stored(
    client: TestClient, user_headers: dict[str, str], database_path: Path
) -> None:
    created = _create_key(client, user_headers, "transactions:read")
    plaintext = created["key"]
    secret = plaintext.split("_", 2)[2]

    with sqlite3.connect(database_path) as connection:
        stored = connection.execute("SELECT key_hash, prefix FROM api_keys").fetchone()
        dump = "\n".join(connection.iterdump())
    connection.close()

    assert stored == (hashlib.sha256(plaintext.encode()).hexdigest(), plaintext[4:12])
    assert plaintext not in dump
    assert secret not in dump


def test_an_api_key_authenticates_with_its_scopes(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    account = create_account(client, user_headers)
    expense = category_id(client, user_headers, "Alimentación", "Mercado")
    reader = _key_headers(_create_key(client, user_headers, "transactions:read"))
    writer = _key_headers(_create_key(client, user_headers, "transactions:write"))
    payload = {
        "kind": "expense",
        "account_id": account["id"],
        "category_id": expense,
        "amount": "45000",
        "description": "Mercado",
    }

    assert client.get("/v1/transactions", headers=reader).status_code == 200
    denied = client.post("/v1/transactions", json=payload, headers=reader)
    assert denied.status_code == 403
    assert denied.json()["error"] == {
        "code": "permission_denied",
        "message": "This API key lacks the transactions:write scope",
    }

    created = client.post("/v1/transactions", json=payload, headers=writer)
    assert created.status_code == 201, created.text
    assert created.json()["source"] == "api"
    assert client.get("/v1/transactions", headers=writer).status_code == 403


@pytest.mark.parametrize(
    ("scope", "allowed", "denied"),
    [
        ("accounts:read", "/v1/accounts", "/v1/net-worth"),
        ("reports:read", "/v1/net-worth", "/v1/accounts"),
        (
            "transactions:read",
            "/v1/transactions",
            "/v1/reports/cash-flow?from=2026-01-01&to=2026-01-31",
        ),
    ],
)
def test_read_scopes_guard_their_routers(
    client: TestClient, user_headers: dict[str, str], scope: str, allowed: str, denied: str
) -> None:
    headers = _key_headers(_create_key(client, user_headers, scope))

    assert client.get(allowed, headers=headers).status_code == 200
    assert client.get(denied, headers=headers).status_code == 403
    # Shared lookups only need a valid key.
    assert client.get("/v1/categories", headers=headers).status_code == 200
    assert client.get("/v1/exchange-rates", headers=headers).status_code == 200
    assert client.get("/v1/me", headers=headers).status_code == 200


def test_sessions_keep_full_access(client: TestClient, user_headers: dict[str, str]) -> None:
    for path in ("/v1/accounts", "/v1/transactions", "/v1/net-worth", "/v1/api-keys"):
        assert client.get(path, headers=user_headers).status_code == 200


def test_api_keys_cannot_manage_keys_accounts_categories_or_admin_resources(
    client: TestClient, admin_headers: dict[str, str]
) -> None:
    every_scope = ["transactions:write", "transactions:read", "accounts:read", "reports:read"]
    headers = _key_headers(_create_key(client, admin_headers, *every_scope))
    account = create_account(client, admin_headers)

    attempts = [
        client.get("/v1/api-keys", headers=headers),
        client.post("/v1/api-keys", json={"name": "x", "scopes": every_scope}, headers=headers),
        client.post(
            "/v1/accounts", json={"name": "B", "type": "cash", "currency": "COP"}, headers=headers
        ),
        client.patch(f"/v1/accounts/{account['id']}", json={"name": "C"}, headers=headers),
        client.post("/v1/categories", json={"name": "G", "kind": "expense"}, headers=headers),
        client.put("/v1/exchange-rates/USD/2026-01-10", json={"rate": "4000"}, headers=headers),
        client.post(
            "/v1/users",
            json={"email": "new@example.com", "name": "New", "password": "long-enough-1"},
            headers=headers,
        ),
    ]

    for response in attempts:
        assert response.status_code == 403, response.text
        assert response.json()["error"]["code"] == "permission_denied"


def test_revoked_keys_are_rejected(client: TestClient, user_headers: dict[str, str]) -> None:
    created = _create_key(client, user_headers, "transactions:read")
    headers = _key_headers(created)
    assert client.get("/v1/transactions", headers=headers).status_code == 200

    assert client.delete(f"/v1/api-keys/{created['id']}", headers=user_headers).status_code == 204
    # Revoking twice is harmless.
    assert client.delete(f"/v1/api-keys/{created['id']}", headers=user_headers).status_code == 204

    response = client.get("/v1/transactions", headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json()["error"]["message"] == "Invalid, expired or revoked API key"
    assert _list_keys(client, user_headers) == []


def test_expired_keys_are_rejected(
    client: TestClient, user_headers: dict[str, str], clock: FrozenClock
) -> None:
    expires_at = (clock.now() + timedelta(days=1)).isoformat()
    created = _create_key(client, user_headers, "transactions:read", expires_at=expires_at)
    headers = _key_headers(created)
    assert created["expires_at"] == "2026-01-16T12:00:00Z"
    assert client.get("/v1/transactions", headers=headers).status_code == 200

    clock.advance(days=1)

    assert client.get("/v1/transactions", headers=headers).status_code == 401
    # Expired keys stay listed until revoked.
    fresh_session = auth_headers(client, "user@example.com")
    assert [key["id"] for key in _list_keys(client, fresh_session)] == [created["id"]]


@pytest.mark.parametrize(
    "token",
    [
        "ftk_unknown0_" + "x" * 43,
        "ftk_",
        "ftk_short",
    ],
)
def test_unknown_keys_are_rejected(client: TestClient, token: str) -> None:
    response = client.get("/v1/transactions", headers=bearer(token))

    assert response.status_code == 401
    assert response.json()["error"]["message"] == "Invalid, expired or revoked API key"


def test_keys_of_inactive_users_are_rejected(
    client: TestClient, create_user: UserFactory, app: Any
) -> None:
    create_user("user@example.com")
    headers = auth_headers(client, "user@example.com")
    key_headers = _key_headers(_create_key(client, headers, "transactions:read"))
    with app.state.engine.begin() as connection:
        connection.exec_driver_sql("UPDATE users SET is_active = 0")

    assert client.get("/v1/transactions", headers=key_headers).status_code == 401


def test_last_used_at_is_recorded_at_most_once_a_minute(
    client: TestClient, user_headers: dict[str, str], clock: FrozenClock
) -> None:
    created = _create_key(client, user_headers, "transactions:read")
    headers = _key_headers(created)

    def last_used() -> str | None:
        return _list_keys(client, user_headers)[0]["last_used_at"]

    assert last_used() is None
    client.get("/v1/transactions", headers=headers)
    assert last_used() == "2026-01-15T12:00:00Z"

    clock.advance(seconds=30)
    client.get("/v1/transactions", headers=headers)
    assert last_used() == "2026-01-15T12:00:00Z"

    clock.advance(seconds=30)
    client.get("/v1/transactions", headers=headers)
    assert last_used() == "2026-01-15T12:01:00Z"


def test_transactions_created_with_a_key_belong_to_its_user(
    client: TestClient, user_headers: dict[str, str], create_user: UserFactory
) -> None:
    account = create_account(client, user_headers)
    expense = category_id(client, user_headers, "Alimentación", "Mercado")
    create_transaction(
        client,
        user_headers,
        kind="expense",
        account_id=account["id"],
        category_id=expense,
        amount="1000",
    )
    create_user("other@example.com")
    other = auth_headers(client, "other@example.com")
    other_key = _key_headers(_create_key(client, other, "transactions:read"))

    assert client.get("/v1/transactions", headers=other_key).json()["items"] == []


def test_users_cannot_revoke_other_users_keys(
    client: TestClient, user_headers: dict[str, str], create_user: UserFactory
) -> None:
    created = _create_key(client, user_headers, "transactions:read")
    create_user("other@example.com")
    other = auth_headers(client, "other@example.com")

    assert client.delete(f"/v1/api-keys/{created['id']}", headers=other).status_code == 404
    assert _list_keys(client, other) == []
    assert len(_list_keys(client, user_headers)) == 1


@pytest.mark.parametrize(
    ("payload", "status"),
    [
        ({"name": " ", "scopes": ["transactions:write"]}, 422),
        ({"name": "x" * 61, "scopes": ["transactions:write"]}, 422),
        ({"name": "Key", "scopes": []}, 422),
        ({"name": "Key", "scopes": ["admin"]}, 422),
        (
            {"name": "Key", "scopes": ["transactions:write"], "expires_at": "2026-01-15T11:00:00Z"},
            422,
        ),
        (
            {"name": "Key", "scopes": ["transactions:write"], "expires_at": "2026-02-01T00:00:00"},
            422,
        ),
        ({"name": "Key", "scopes": ["transactions:write"], "key": "ftk_chosen"}, 422),
    ],
)
def test_invalid_key_requests_are_rejected(
    client: TestClient, user_headers: dict[str, str], payload: dict[str, Any], status: int
) -> None:
    response = client.post("/v1/api-keys", json=payload, headers=user_headers)

    assert response.status_code == status, response.text


def test_a_user_can_have_at_most_twenty_active_keys(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    keys = [_create_key(client, user_headers, "transactions:read") for _ in range(20)]

    response = client.post(
        "/v1/api-keys", json={"name": "One more", "scopes": ["reports:read"]}, headers=user_headers
    )
    assert response.status_code == 409

    client.delete(f"/v1/api-keys/{keys[0]['id']}", headers=user_headers)
    _create_key(client, user_headers, "reports:read")


class TestRateLimit:
    @pytest.fixture
    def settings(self, database_path: Path) -> Settings:
        return build_settings(
            database_url=f"sqlite:///{database_path}", api_key_rate_limit_per_minute=2
        )

    def test_each_key_is_limited_per_minute(
        self, client: TestClient, user_headers: dict[str, str], clock: FrozenClock
    ) -> None:
        first = _key_headers(_create_key(client, user_headers, "transactions:read"))
        second = _key_headers(_create_key(client, user_headers, "transactions:read"))

        assert client.get("/v1/transactions", headers=first).status_code == 200
        clock.advance(seconds=20)
        assert client.get("/v1/transactions", headers=first).status_code == 200
        limited = client.get("/v1/transactions", headers=first)
        assert limited.status_code == 429
        assert limited.headers["retry-after"] == "40"
        assert limited.json()["error"]["code"] == "rate_limited"
        # Other keys and sessions are not affected.
        assert client.get("/v1/transactions", headers=second).status_code == 200
        for _ in range(3):
            assert client.get("/v1/transactions", headers=user_headers).status_code == 200

        clock.advance(seconds=40)
        assert client.get("/v1/transactions", headers=first).status_code == 200


def test_a_denied_request_still_counts_as_a_use(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    headers = _key_headers(_create_key(client, user_headers, "transactions:read"))

    assert client.get("/v1/net-worth", headers=headers).status_code == 403

    assert _list_keys(client, user_headers)[0]["last_used_at"] == "2026-01-15T12:00:00Z"
