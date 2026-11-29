"""Application settings, loaded from environment variables and an optional ``.env`` file.

The ``TURSO_DATABASE_URL`` / ``TURSO_AUTH_TOKEN`` variables of the previous API are deliberately
ignored: they point to the old database (the source of the Phase 3 data migration). This API
uses its own database, configured through ``DATABASE_URL`` / ``DATABASE_AUTH_TOKEN``.
"""

import logging
from functools import lru_cache
from typing import Annotated, Any, Literal

from fastapi import Request
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from app.core.clock import is_valid_timezone

AppEnv = Literal["development", "test", "production"]

DEFAULT_DEVELOPMENT_DATABASE_URL = "sqlite:///./finance-dev.db"
DEFAULT_DEVELOPMENT_CORS_ORIGINS = ("http://localhost:5173",)
MIN_JWT_SECRET_LENGTH = 32
JWT_SECRET_GENERATION_HINT = 'python -c "import secrets; print(secrets.token_urlsafe(48))"'
LIBSQL_SCHEME = "libsql://"
LIBSQL_DRIVER_PREFIX = "sqlite+libsql://"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # Treat `NAME=` (as in .env.example) as "not set" so defaults apply.
        env_ignore_empty=True,
    )

    app_env: AppEnv = "development"
    database_url: str | None = None
    database_auth_token: SecretStr | None = None
    # Defaults to an empty secret so a missing value fails with the same helpful message.
    auth_jwt_secret: SecretStr = Field(default=SecretStr(""), validate_default=True)
    access_token_ttl_minutes: int = Field(default=15, gt=0)
    refresh_token_ttl_days: int = Field(default=30, gt=0)
    # Per API key and per process: see docs/design/phase-4-capture.md, section 3.
    api_key_rate_limit_per_minute: int = Field(default=60, gt=0)
    cors_origins: Annotated[list[str] | None, NoDecode] = None
    default_timezone: str = "America/Bogota"
    sql_echo: bool = False
    log_level: str = "INFO"

    @field_validator("app_env", mode="before")
    @classmethod
    def _normalize_app_env(cls, value: Any) -> Any:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("auth_jwt_secret")
    @classmethod
    def _validate_jwt_secret(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value()) < MIN_JWT_SECRET_LENGTH:
            raise ValueError(
                f"AUTH_JWT_SECRET must be set and at least {MIN_JWT_SECRET_LENGTH} characters "
                f"long. Generate one with: {JWT_SECRET_GENERATION_HINT}"
            )
        return value

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_cors_origins(cls, value: Any) -> Any:
        if isinstance(value, str):
            return [origin.strip() for origin in value.split(",") if origin.strip()]
        return value

    @field_validator("default_timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        if not is_valid_timezone(value):
            raise ValueError(f"DEFAULT_TIMEZONE {value!r} is not a valid IANA timezone")
        return value

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        level = value.strip().upper()
        if level not in logging.getLevelNamesMapping():
            raise ValueError(f"LOG_LEVEL {value!r} is not a valid logging level")
        return level

    @model_validator(mode="after")
    def _apply_environment_defaults(self) -> "Settings":
        if self.database_url is None:
            if self.app_env == "production":
                raise ValueError("DATABASE_URL is required when APP_ENV=production")
            self.database_url = DEFAULT_DEVELOPMENT_DATABASE_URL
        if self.cors_origins is None:
            self.cors_origins = (
                list(DEFAULT_DEVELOPMENT_CORS_ORIGINS) if self.app_env == "development" else []
            )
        return self

    @property
    def sqlalchemy_database_url(self) -> str:
        """SQLAlchemy URL, translating Turso ``libsql://host`` URLs to the libSQL dialect."""
        url = self.database_url or DEFAULT_DEVELOPMENT_DATABASE_URL
        if not url.startswith(LIBSQL_SCHEME):
            return url
        location = url.removeprefix(LIBSQL_SCHEME).rstrip("/")
        separator = "&" if "?" in location else "?"
        return f"{LIBSQL_DRIVER_PREFIX}{location}{separator}secure=true"

    @property
    def database_connect_args(self) -> dict[str, Any]:
        """Driver connect arguments derived from settings (the Turso auth token)."""
        if self.sqlalchemy_database_url.startswith(LIBSQL_DRIVER_PREFIX) and (
            self.database_auth_token is not None
        ):
            return {"auth_token": self.database_auth_token.get_secret_value()}
        return {}


@lru_cache
def get_settings() -> Settings:
    """Settings built from the process environment (cached for the process lifetime)."""
    return Settings()


def get_request_settings(request: Request) -> Settings:
    """FastAPI dependency returning the settings the application was created with."""
    return request.app.state.settings
