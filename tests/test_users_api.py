import io

import pytest
from fastapi.testclient import TestClient

from app import cli
from app.core.config import Settings
from app.identity.domain import Role
from tests.support import UserFactory, bearer, login

NEW_USER = {
    "email": "New.User@Example.com",
    "name": "New User",
    "password": "a-strong-password",
    "role": "USER",
}


@pytest.fixture
def admin_headers(client: TestClient, create_user: UserFactory) -> dict[str, str]:
    create_user("admin@example.com", role=Role.ADMIN)
    return bearer(login(client, "admin@example.com")["access_token"])


def test_admin_creates_user(client: TestClient, admin_headers: dict[str, str]) -> None:
    response = client.post("/v1/users", json=NEW_USER, headers=admin_headers)

    assert response.status_code == 201
    body = response.json()
    assert body == {
        "id": body["id"],
        "email": "new.user@example.com",
        "name": "New User",
        "role": "USER",
        "timezone": "America/Bogota",
    }
    assert "password" not in response.text
    # The new account can log in right away.
    login(client, "new.user@example.com", "a-strong-password")


def test_admin_can_set_role_and_timezone(client: TestClient, admin_headers: dict[str, str]) -> None:
    payload = {**NEW_USER, "role": "ADMIN", "timezone": "Europe/Madrid"}

    response = client.post("/v1/users", json=payload, headers=admin_headers)

    assert response.status_code == 201
    assert response.json()["role"] == "ADMIN"
    assert response.json()["timezone"] == "Europe/Madrid"


def test_non_admin_cannot_create_users(client: TestClient, create_user: UserFactory) -> None:
    create_user("regular@example.com")
    headers = bearer(login(client, "regular@example.com")["access_token"])

    response = client.post("/v1/users", json=NEW_USER, headers=headers)

    assert response.status_code == 403
    assert response.json() == {
        "error": {"code": "permission_denied", "message": "Administrator role required"}
    }


def test_anonymous_cannot_create_users(client: TestClient) -> None:
    response = client.post("/v1/users", json=NEW_USER)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "authentication_failed"


def test_duplicate_email_returns_409(client: TestClient, admin_headers: dict[str, str]) -> None:
    client.post("/v1/users", json=NEW_USER, headers=admin_headers)
    duplicate = {**NEW_USER, "email": "  new.user@EXAMPLE.com "}

    response = client.post("/v1/users", json=duplicate, headers=admin_headers)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "conflict"


def test_short_password_returns_422(client: TestClient, admin_headers: dict[str, str]) -> None:
    response = client.post(
        "/v1/users", json={**NEW_USER, "password": "short"}, headers=admin_headers
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert "at least 8 characters" in response.json()["error"]["message"]


def test_invalid_timezone_returns_422(client: TestClient, admin_headers: dict[str, str]) -> None:
    response = client.post(
        "/v1/users", json={**NEW_USER, "timezone": "Not/AZone"}, headers=admin_headers
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_cli_creates_user_reading_password_from_stdin(
    client: TestClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("cli-password-123\n"))

    exit_code = cli.main(
        [
            "create-user",
            "--email",
            "Cli@Example.com",
            "--name",
            "Cli Admin",
            "--role",
            "admin",
            "--password-stdin",
        ],
        settings=settings,
    )

    assert exit_code == 0
    assert "cli@example.com" in capsys.readouterr().out
    tokens = login(client, "cli@example.com", "cli-password-123")
    me = client.get("/v1/me", headers=bearer(tokens["access_token"])).json()
    assert me["role"] == "ADMIN"


def test_cli_reports_domain_errors(
    client: TestClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))

    exit_code = cli.main(
        ["create-user", "--email", "a@example.com", "--name", "A", "--password-stdin"],
        settings=settings,
    )

    assert exit_code == 1
    assert "at least 8 characters" in capsys.readouterr().err
