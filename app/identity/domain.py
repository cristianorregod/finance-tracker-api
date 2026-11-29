"""Identity domain model and the ports (repository protocols) its use cases depend on."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal, Protocol

AuthMethod = Literal["jwt", "api_key"]

# Scope granted to interactive (JWT) sessions. API keys (Phase 4) carry explicit scopes.
FULL_ACCESS_SCOPE = "*"


class Role(StrEnum):
    # Uppercase values stay compatible with the legacy users table.
    ADMIN = "ADMIN"
    USER = "USER"


@dataclass(frozen=True, slots=True)
class Principal:
    """The authenticated caller, independent of how it authenticated."""

    user_id: int
    role: Role
    scopes: frozenset[str]
    auth_method: AuthMethod

    @property
    def is_admin(self) -> bool:
        return self.role is Role.ADMIN

    def has_scope(self, scope: str) -> bool:
        return FULL_ACCESS_SCOPE in self.scopes or scope in self.scopes


@dataclass(frozen=True, slots=True)
class TokenPair:
    access_token: str
    refresh_token: str
    expires_in: int
    token_type: str = "bearer"


@dataclass(frozen=True, slots=True)
class User:
    id: int
    email: str
    name: str
    password_hash: str
    role: Role
    timezone: str
    # ISO 4217 code used for reports and net worth.
    base_currency: str
    is_active: bool
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class RefreshToken:
    id: int
    user_id: int
    token_hash: str
    family_id: str
    expires_at: datetime
    revoked_at: datetime | None
    replaced_by_id: int | None
    created_at: datetime


class UserRepository(Protocol):
    def get_by_id(self, user_id: int) -> User | None: ...

    def list_ids(self) -> list[int]: ...

    def get_by_email(self, email: str) -> User | None: ...

    def add(
        self,
        *,
        email: str,
        name: str,
        password_hash: str,
        role: Role,
        timezone: str,
        base_currency: str,
        now: datetime,
    ) -> User:
        """Persist a new user. Raises ConflictError if the email is already taken."""
        ...


class UserProvisioner(Protocol):
    def provision(self, user_id: int) -> None:
        """Create what every new user starts with (e.g. default categories), in the same unit
        of work as the user."""
        ...


class RefreshTokenRepository(Protocol):
    def add(
        self,
        *,
        user_id: int,
        token_hash: str,
        family_id: str,
        expires_at: datetime,
        now: datetime,
    ) -> RefreshToken: ...

    def get_by_hash(self, token_hash: str) -> RefreshToken | None: ...

    def mark_replaced(self, token_id: int, *, replaced_by_id: int, revoked_at: datetime) -> bool:
        """Revoke a still-active token as rotated. Returns False if it was already revoked."""
        ...

    def revoke_family(self, family_id: str, *, revoked_at: datetime) -> int:
        """Revoke every active token of a family. Returns how many were revoked."""
        ...


class UnitOfWork(Protocol):
    def commit(self) -> None: ...
