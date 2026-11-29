"""Identity domain model and the ports (repository protocols) its use cases depend on."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal, Protocol

AuthMethod = Literal["jwt", "api_key"]

# Scope granted to interactive (JWT) sessions. API keys carry explicit scopes.
FULL_ACCESS_SCOPE = "*"


class Scope(StrEnum):
    """What an API key may do (docs/design/phase-4-capture.md, section 1)."""

    TRANSACTIONS_WRITE = "transactions:write"
    TRANSACTIONS_READ = "transactions:read"
    ACCOUNTS_READ = "accounts:read"
    REPORTS_READ = "reports:read"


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
    # The key used, when auth_method is "api_key".
    api_key_id: int | None = None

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


@dataclass(frozen=True, slots=True)
class ApiKey:
    id: int
    user_id: int
    name: str
    # Public part of the key, shown in listings as `ftk_<prefix>`.
    prefix: str
    # SHA-256 of the whole key. The plaintext is never stored.
    key_hash: str
    scopes: tuple[Scope, ...]
    expires_at: datetime | None
    revoked_at: datetime | None
    last_used_at: datetime | None
    created_at: datetime

    def is_usable(self, now: datetime) -> bool:
        return self.revoked_at is None and (self.expires_at is None or self.expires_at > now)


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


class ApiKeyRepository(Protocol):
    def add(
        self,
        *,
        user_id: int,
        name: str,
        prefix: str,
        key_hash: str,
        scopes: tuple[Scope, ...],
        expires_at: datetime | None,
        now: datetime,
    ) -> ApiKey: ...

    def get(self, user_id: int, key_id: int) -> ApiKey | None:
        """The key if it exists and belongs to ``user_id``."""
        ...

    def get_by_hash(self, key_hash: str) -> ApiKey | None: ...

    def list_unrevoked(self, user_id: int) -> list[ApiKey]:
        """The user's keys that are not revoked (expired ones included), newest first."""
        ...

    def revoke(self, key_id: int, *, now: datetime) -> None: ...

    def touch(self, key_id: int, *, now: datetime) -> None:
        """Set ``last_used_at``."""
        ...


class ApiKeyUsage(Protocol):
    def record_use(self, key_id: int, *, now: datetime) -> None:
        """Record that the key was just used, independently of the request's own unit of
        work: the use counts even if the request then fails (missing scope, rate limit)."""
        ...


class UnitOfWork(Protocol):
    def commit(self) -> None: ...
