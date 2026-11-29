from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy import update

from app.identity.infrastructure import UserModel
from tests.support import DEFAULT_PASSWORD, FrozenClock, UserFactory, bearer, login


def _refresh(client: TestClient, refresh_token: str) -> Response:
    return client.post("/v1/auth/refresh", json={"refresh_token": refresh_token})


def _assert_authentication_failed(response: Response) -> None:
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "authentication_failed"
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_login_returns_token_pair(client: TestClient, create_user: UserFactory) -> None:
    create_user("ana@example.com")

    body = login(client, "ana@example.com")

    assert body["token_type"] == "bearer"
    assert body["expires_in"] == 15 * 60
    assert body["access_token"]
    assert body["refresh_token"]


def test_login_failures_are_indistinguishable(client: TestClient, create_user: UserFactory) -> None:
    create_user("active@example.com")
    create_user("inactive@example.com", is_active=False)

    attempts = [
        {"email": "unknown@example.com", "password": DEFAULT_PASSWORD},
        {"email": "active@example.com", "password": "wrong-password"},
        {"email": "inactive@example.com", "password": DEFAULT_PASSWORD},
    ]
    responses = [client.post("/v1/auth/login", json=attempt) for attempt in attempts]

    for response in responses:
        _assert_authentication_failed(response)
    assert responses[0].json() == {
        "error": {"code": "authentication_failed", "message": "Invalid email or password"}
    }
    assert responses[0].json() == responses[1].json() == responses[2].json()


def test_login_email_is_case_insensitive(client: TestClient, create_user: UserFactory) -> None:
    create_user("Mixed.Case@Example.com")

    body = login(client, "  MIXED.case@example.COM ")

    me = client.get("/v1/me", headers=bearer(body["access_token"]))
    assert me.json()["email"] == "mixed.case@example.com"


def test_me_returns_current_user(client: TestClient, create_user: UserFactory) -> None:
    user = create_user("ana@example.com", name="Ana", timezone="Europe/Madrid")
    tokens = login(client, "ana@example.com")

    response = client.get("/v1/me", headers=bearer(tokens["access_token"]))

    assert response.status_code == 200
    assert response.json() == {
        "id": user.id,
        "email": "ana@example.com",
        "name": "Ana",
        "role": "USER",
        "timezone": "Europe/Madrid",
        "base_currency": "COP",
    }


def test_me_without_token_returns_401_envelope(client: TestClient) -> None:
    response = client.get("/v1/me")

    _assert_authentication_failed(response)
    assert response.json() == {
        "error": {"code": "authentication_failed", "message": "Not authenticated"}
    }


def test_me_with_invalid_token_returns_401(client: TestClient) -> None:
    _assert_authentication_failed(client.get("/v1/me", headers=bearer("not-a-jwt")))
    _assert_authentication_failed(client.get("/v1/me", headers={"Authorization": "Basic abc"}))


def test_expired_access_token_is_rejected(
    client: TestClient, create_user: UserFactory, clock: FrozenClock
) -> None:
    create_user("ana@example.com")
    tokens = login(client, "ana@example.com")

    clock.advance(minutes=16)

    _assert_authentication_failed(client.get("/v1/me", headers=bearer(tokens["access_token"])))


def test_access_token_of_deactivated_user_is_rejected(
    app: FastAPI, client: TestClient, create_user: UserFactory
) -> None:
    user = create_user("ana@example.com")
    tokens = login(client, "ana@example.com")

    with app.state.session_factory() as session:
        session.execute(update(UserModel).where(UserModel.id == user.id).values(is_active=False))
        session.commit()

    _assert_authentication_failed(client.get("/v1/me", headers=bearer(tokens["access_token"])))


def test_refresh_rotates_tokens(client: TestClient, create_user: UserFactory) -> None:
    create_user("ana@example.com")
    first = login(client, "ana@example.com")

    second_response = _refresh(client, first["refresh_token"])
    assert second_response.status_code == 200
    second = second_response.json()
    assert second["refresh_token"] != first["refresh_token"]
    assert client.get("/v1/me", headers=bearer(second["access_token"])).status_code == 200

    # The new refresh token works...
    third_response = _refresh(client, second["refresh_token"])
    assert third_response.status_code == 200
    # ...and the rotated one cannot be used again.
    _assert_authentication_failed(_refresh(client, first["refresh_token"]))


def test_reusing_rotated_refresh_token_revokes_the_family(
    client: TestClient, create_user: UserFactory
) -> None:
    create_user("ana@example.com")
    first = login(client, "ana@example.com")
    second = _refresh(client, first["refresh_token"]).json()
    other_session = login(client, "ana@example.com")

    _assert_authentication_failed(_refresh(client, first["refresh_token"]))

    # The newest token of the compromised family stopped working too.
    _assert_authentication_failed(_refresh(client, second["refresh_token"]))
    # Sessions from other logins (other families) are unaffected.
    assert _refresh(client, other_session["refresh_token"]).status_code == 200


def test_expired_refresh_token_is_rejected(
    client: TestClient, create_user: UserFactory, clock: FrozenClock
) -> None:
    create_user("ana@example.com")
    tokens = login(client, "ana@example.com")

    clock.advance(days=30, seconds=1)

    _assert_authentication_failed(_refresh(client, tokens["refresh_token"]))


def test_unknown_refresh_token_is_rejected(client: TestClient) -> None:
    _assert_authentication_failed(_refresh(client, "unknown-token"))


def test_logout_revokes_the_family(client: TestClient, create_user: UserFactory) -> None:
    create_user("ana@example.com")
    first = login(client, "ana@example.com")
    second = _refresh(client, first["refresh_token"]).json()

    response = client.post("/v1/auth/logout", json={"refresh_token": first["refresh_token"]})

    assert response.status_code == 204
    assert response.content == b""
    _assert_authentication_failed(_refresh(client, second["refresh_token"]))


def test_logout_is_idempotent(client: TestClient) -> None:
    response = client.post("/v1/auth/logout", json={"refresh_token": "unknown-token"})

    assert response.status_code == 204


def test_validation_errors_use_the_error_envelope(client: TestClient) -> None:
    response = client.post("/v1/auth/login", json={"email": "ana@example.com"})

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert error["message"] == "Request validation failed"
    assert error["details"] == [
        {"type": "missing", "loc": ["body", "password"], "msg": "Field required"}
    ]
