from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.main import create_app
from tests.support import build_settings


def test_health_reports_ok(client: TestClient) -> None:
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_unknown_route_uses_the_error_envelope(client: TestClient) -> None:
    response = client.get("/does-not-exist")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_unhandled_errors_return_a_generic_500(app: FastAPI) -> None:
    @app.get("/boom")
    def boom() -> None:
        raise RuntimeError("database password is hunter2")

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/boom")

    assert response.status_code == 500
    assert response.json() == {
        "error": {"code": "internal_error", "message": "Internal server error"}
    }
    assert "hunter2" not in response.text


def test_cors_allows_configured_origins_without_credentials(tmp_path: Path) -> None:
    settings = build_settings(
        database_url=f"sqlite:///{tmp_path / 'cors.db'}", cors_origins="https://app.example.com"
    )

    with TestClient(create_app(settings)) as client:
        allowed = client.get("/health", headers={"Origin": "https://app.example.com"})
        other = client.get("/health", headers={"Origin": "https://evil.example.com"})

    assert allowed.headers["access-control-allow-origin"] == "https://app.example.com"
    assert "access-control-allow-credentials" not in allowed.headers
    assert "access-control-allow-origin" not in other.headers


def test_cors_wildcard_allows_any_origin_without_credentials(tmp_path: Path) -> None:
    settings = build_settings(database_url=f"sqlite:///{tmp_path / 'cors.db'}", cors_origins="*")

    with TestClient(create_app(settings)) as client:
        simple = client.get("/health", headers={"Origin": "https://any.example.org"})
        preflight = client.options(
            "/v1/transactions",
            headers={
                "Origin": "https://any.example.org",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization,content-type",
            },
        )

    assert simple.headers["access-control-allow-origin"] == "*"
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == "*"
    assert "access-control-allow-credentials" not in preflight.headers
