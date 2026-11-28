import pytest
from pydantic import ValidationError

from app.core.config import DEFAULT_DEVELOPMENT_DATABASE_URL, Settings
from app.core.db import create_db_engine
from tests.support import TEST_JWT_SECRET, build_settings


def test_short_jwt_secret_is_rejected_with_generation_hint() -> None:
    with pytest.raises(ValidationError) as exc_info:
        build_settings(auth_jwt_secret="too-short")

    message = str(exc_info.value)
    assert "AUTH_JWT_SECRET" in message
    assert "at least 32 characters" in message
    assert "secrets.token_urlsafe(48)" in message


def test_missing_jwt_secret_is_rejected_with_generation_hint() -> None:
    with pytest.raises(ValidationError) as exc_info:
        Settings(_env_file=None)

    assert "secrets.token_urlsafe(48)" in str(exc_info.value)


def test_settings_are_read_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTH_JWT_SECRET", TEST_JWT_SECRET)
    monkeypatch.setenv("ACCESS_TOKEN_TTL_MINUTES", "5")
    monkeypatch.setenv("CORS_ORIGINS", "https://app.example.com, https://admin.example.com")

    settings = Settings(_env_file=None)

    assert settings.auth_jwt_secret.get_secret_value() == TEST_JWT_SECRET
    assert settings.access_token_ttl_minutes == 5
    assert settings.cors_origins == ["https://app.example.com", "https://admin.example.com"]


def test_libsql_url_is_converted_and_auth_token_passed_as_connect_arg() -> None:
    settings = build_settings(
        database_url="libsql://finance-db.example.turso.io",
        database_auth_token="turso-token",
    )

    assert (
        settings.sqlalchemy_database_url
        == "sqlite+libsql://finance-db.example.turso.io?secure=true"
    )
    assert settings.database_connect_args == {"auth_token": "turso-token"}

    # The libSQL dialect turns it into an HTTPS URL; no connection is opened here.
    engine = create_db_engine(settings)
    connect_args, _ = engine.dialect.create_connect_args(engine.url)
    assert connect_args == ["https://finance-db.example.turso.io"]
    engine.dispose()


def test_auth_token_is_not_passed_to_plain_sqlite() -> None:
    settings = build_settings(database_url="sqlite:///./local.db", database_auth_token="ignored")

    assert settings.database_connect_args == {}


def test_production_requires_database_url() -> None:
    with pytest.raises(ValidationError, match="DATABASE_URL is required"):
        build_settings(app_env="production")


def test_development_defaults() -> None:
    settings = build_settings(app_env="development")

    assert settings.database_url == DEFAULT_DEVELOPMENT_DATABASE_URL
    assert settings.cors_origins == ["http://localhost:5173"]
    assert settings.default_timezone == "America/Bogota"
    assert settings.access_token_ttl_minutes == 15
    assert settings.refresh_token_ttl_days == 30


def test_cors_origins_default_to_empty_outside_development() -> None:
    settings = build_settings(app_env="production", database_url="sqlite:///./prod.db")

    assert settings.cors_origins == []


def test_invalid_timezone_is_rejected() -> None:
    with pytest.raises(ValidationError, match="not a valid IANA timezone"):
        build_settings(default_timezone="Mars/Olympus_Mons")


def test_legacy_turso_variables_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TURSO_DATABASE_URL", "libsql://legacy-production.turso.io")
    monkeypatch.setenv("TURSO_AUTH_TOKEN", "legacy-token")

    settings = build_settings(app_env="development")

    assert settings.database_url == DEFAULT_DEVELOPMENT_DATABASE_URL
    assert settings.database_auth_token is None
    assert settings.database_connect_args == {}


def test_empty_environment_values_fall_back_to_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    # Copying .env.example leaves variables empty; they must behave as unset.
    monkeypatch.setenv("AUTH_JWT_SECRET", TEST_JWT_SECRET)
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("ACCESS_TOKEN_TTL_MINUTES", "")

    settings = Settings(_env_file=None)

    assert settings.database_url == DEFAULT_DEVELOPMENT_DATABASE_URL
    assert settings.access_token_ttl_minutes == 15
