"""Identity use cases. Pure Python: depends only on ports, security helpers and the clock."""

import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import NoReturn

from app.core.clock import Clock, is_valid_timezone
from app.core.errors import (
    AuthenticationError,
    ConflictError,
    DomainValidationError,
    NotFoundError,
)
from app.core.security import (
    BCRYPT_MAX_PASSWORD_BYTES,
    AccessTokenCodec,
    generate_api_key,
    generate_opaque_token,
    hash_password,
    hash_token,
    verify_password,
)
from app.currencies.domain import DEFAULT_BASE_CURRENCY
from app.identity.domain import (
    ApiKey,
    ApiKeyRepository,
    ApiKeyUsage,
    RefreshToken,
    RefreshTokenRepository,
    Role,
    Scope,
    TokenPair,
    UnitOfWork,
    User,
    UserProvisioner,
    UserRepository,
)

INVALID_CREDENTIALS_MESSAGE = "Invalid email or password"
INVALID_REFRESH_TOKEN_MESSAGE = "Invalid or expired refresh token"
INVALID_API_KEY_MESSAGE = "Invalid, expired or revoked API key"
API_KEY_NOT_FOUND_MESSAGE = "API key not found"
MAX_API_KEY_NAME_LENGTH = 60
MAX_ACTIVE_API_KEYS = 20
# `last_used_at` is written at most this often, so authenticated reads rarely write.
LAST_USED_RESOLUTION = timedelta(minutes=1)
MIN_PASSWORD_LENGTH = 8
MAX_EMAIL_LENGTH = 320
MAX_NAME_LENGTH = 200
_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# Verified when the email is unknown so the response time does not reveal which emails exist.
# Same cost factor (12) as real hashes; the plaintext is a discarded random value.
_DUMMY_PASSWORD_HASH = "$2b$12$Ng5ou9KDh3D5TN/w7.4jnufcdbXI/is/4tlfzQTApOI5R2WzYkWji"


def normalize_email(email: str) -> str:
    return email.strip().lower()


def _new_family_id() -> str:
    return str(uuid.uuid4())


class AuthService:
    def __init__(
        self,
        *,
        users: UserRepository,
        refresh_tokens: RefreshTokenRepository,
        unit_of_work: UnitOfWork,
        access_tokens: AccessTokenCodec,
        clock: Clock,
        refresh_token_ttl: timedelta,
    ) -> None:
        self._users = users
        self._refresh_tokens = refresh_tokens
        self._unit_of_work = unit_of_work
        self._access_tokens = access_tokens
        self._clock = clock
        self._refresh_token_ttl = refresh_token_ttl

    def login(self, email: str, password: str) -> TokenPair:
        user = self._users.get_by_email(normalize_email(email))
        if user is None:
            verify_password(password, _DUMMY_PASSWORD_HASH)
            raise AuthenticationError(INVALID_CREDENTIALS_MESSAGE)
        if not verify_password(password, user.password_hash) or not user.is_active:
            raise AuthenticationError(INVALID_CREDENTIALS_MESSAGE)
        token_pair, _ = self._issue_token_pair(user, family_id=_new_family_id())
        return token_pair

    def refresh(self, refresh_token: str) -> TokenPair:
        now = self._clock.now()
        stored = self._refresh_tokens.get_by_hash(hash_token(refresh_token))
        if stored is None:
            raise AuthenticationError(INVALID_REFRESH_TOKEN_MESSAGE)
        if stored.revoked_at is not None:
            self._revoke_family_after_reuse(stored)
        if stored.expires_at <= now:
            raise AuthenticationError(INVALID_REFRESH_TOKEN_MESSAGE)

        user = self._users.get_by_id(stored.user_id)
        if user is None or not user.is_active:
            raise AuthenticationError(INVALID_REFRESH_TOKEN_MESSAGE)

        token_pair, replacement = self._issue_token_pair(user, family_id=stored.family_id)
        rotated = self._refresh_tokens.mark_replaced(
            stored.id, replaced_by_id=replacement.id, revoked_at=now
        )
        if not rotated:
            # A concurrent request rotated the same token first: treat it as reuse.
            self._revoke_family_after_reuse(stored)
        return token_pair

    def logout(self, refresh_token: str) -> None:
        stored = self._refresh_tokens.get_by_hash(hash_token(refresh_token))
        if stored is None:
            return
        self._refresh_tokens.revoke_family(stored.family_id, revoked_at=self._clock.now())

    def _revoke_family_after_reuse(self, token: RefreshToken) -> NoReturn:
        """A revoked token was presented again: assume it leaked and end the whole session."""
        self._refresh_tokens.revoke_family(token.family_id, revoked_at=self._clock.now())
        # Commit before raising: the request transaction is rolled back on errors, and the
        # revocation must survive it.
        self._unit_of_work.commit()
        raise AuthenticationError(INVALID_REFRESH_TOKEN_MESSAGE)

    def _issue_token_pair(self, user: User, *, family_id: str) -> tuple[TokenPair, RefreshToken]:
        now = self._clock.now()
        raw_refresh_token = generate_opaque_token()
        stored = self._refresh_tokens.add(
            user_id=user.id,
            token_hash=hash_token(raw_refresh_token),
            family_id=family_id,
            expires_at=now + self._refresh_token_ttl,
            now=now,
        )
        token_pair = TokenPair(
            access_token=self._access_tokens.encode(user_id=user.id, role=user.role.value),
            refresh_token=raw_refresh_token,
            expires_in=self._access_tokens.ttl_seconds,
        )
        return token_pair, stored


class UserService:
    def __init__(
        self,
        *,
        users: UserRepository,
        clock: Clock,
        default_timezone: str,
        provisioner: UserProvisioner,
    ) -> None:
        self._users = users
        self._clock = clock
        self._default_timezone = default_timezone
        self._provisioner = provisioner

    def get_user(self, user_id: int) -> User | None:
        return self._users.get_by_id(user_id)

    def create_user(
        self,
        *,
        email: str,
        name: str,
        password: str,
        role: Role,
        timezone: str | None = None,
    ) -> User:
        email = normalize_email(email)
        name = name.strip()
        timezone = timezone.strip() if timezone is not None else self._default_timezone

        if len(email) > MAX_EMAIL_LENGTH or not _EMAIL_PATTERN.match(email):
            raise DomainValidationError("Email address is not valid")
        if not name or len(name) > MAX_NAME_LENGTH:
            raise DomainValidationError(f"Name must be between 1 and {MAX_NAME_LENGTH} characters")
        if len(password) < MIN_PASSWORD_LENGTH:
            raise DomainValidationError(
                f"Password must be at least {MIN_PASSWORD_LENGTH} characters long"
            )
        if len(password.encode("utf-8")) > BCRYPT_MAX_PASSWORD_BYTES:
            raise DomainValidationError(
                f"Password must be at most {BCRYPT_MAX_PASSWORD_BYTES} bytes long"
            )
        if not is_valid_timezone(timezone):
            raise DomainValidationError(f"Timezone {timezone!r} is not a valid IANA timezone")
        if self._users.get_by_email(email) is not None:
            raise ConflictError("A user with this email already exists")

        user = self._users.add(
            email=email,
            name=name,
            password_hash=hash_password(password),
            role=role,
            timezone=timezone,
            base_currency=DEFAULT_BASE_CURRENCY.code,
            now=self._clock.now(),
        )
        self._provisioner.provision(user.id)
        return user


@dataclass(frozen=True, slots=True)
class CreatedApiKey:
    api_key: ApiKey
    # Returned to the user exactly once and never stored.
    plaintext: str


def _parse_scopes(scopes: Iterable[str]) -> tuple[Scope, ...]:
    parsed: dict[Scope, None] = {}
    for value in scopes:
        try:
            parsed[Scope(value)] = None
        except ValueError as exc:
            raise DomainValidationError(f"Unknown scope {value!r}") from exc
    if not parsed:
        raise DomainValidationError("An API key needs at least one scope")
    return tuple(parsed)


class ApiKeyService:
    """API keys for integrations (iPhone Shortcuts, MCP): created and revoked from a session,
    then used as ``Authorization: Bearer ftk_...`` with a fixed set of scopes."""

    def __init__(
        self,
        *,
        api_keys: ApiKeyRepository,
        users: UserRepository,
        usage: ApiKeyUsage,
        clock: Clock,
    ) -> None:
        self._api_keys = api_keys
        self._users = users
        self._usage = usage
        self._clock = clock

    def create_key(
        self,
        user_id: int,
        *,
        name: str,
        scopes: Iterable[str],
        expires_at: datetime | None = None,
    ) -> CreatedApiKey:
        name = name.strip()
        if not name or len(name) > MAX_API_KEY_NAME_LENGTH:
            raise DomainValidationError(
                f"Name must be between 1 and {MAX_API_KEY_NAME_LENGTH} characters"
            )
        parsed_scopes = _parse_scopes(scopes)
        now = self._clock.now()
        if expires_at is not None:
            if expires_at.tzinfo is None or expires_at.utcoffset() is None:
                raise DomainValidationError("expires_at must include a timezone")
            if expires_at <= now:
                raise DomainValidationError("expires_at must be in the future")
        usable = [key for key in self._api_keys.list_unrevoked(user_id) if key.is_usable(now)]
        if len(usable) >= MAX_ACTIVE_API_KEYS:
            raise ConflictError(
                f"A user can have at most {MAX_ACTIVE_API_KEYS} active API keys; revoke one first"
            )

        prefix, plaintext = generate_api_key()
        api_key = self._api_keys.add(
            user_id=user_id,
            name=name,
            prefix=prefix,
            key_hash=hash_token(plaintext),
            scopes=parsed_scopes,
            expires_at=expires_at,
            now=now,
        )
        return CreatedApiKey(api_key=api_key, plaintext=plaintext)

    def list_keys(self, user_id: int) -> list[ApiKey]:
        return self._api_keys.list_unrevoked(user_id)

    def revoke_key(self, user_id: int, key_id: int) -> None:
        """Revoke a key for good. Revoking an already revoked key does nothing."""
        api_key = self._api_keys.get(user_id, key_id)
        if api_key is None:
            raise NotFoundError(API_KEY_NOT_FOUND_MESSAGE)
        self._api_keys.revoke(api_key.id, now=self._clock.now())

    def authenticate(self, raw_key: str) -> tuple[ApiKey, User]:
        """Resolve a presented key. Unknown, revoked and expired keys, and keys of inactive
        users, all fail with the same message."""
        now = self._clock.now()
        api_key = self._api_keys.get_by_hash(hash_token(raw_key))
        if api_key is None or not api_key.is_usable(now):
            raise AuthenticationError(INVALID_API_KEY_MESSAGE)
        user = self._users.get_by_id(api_key.user_id)
        if user is None or not user.is_active:
            raise AuthenticationError(INVALID_API_KEY_MESSAGE)
        if api_key.last_used_at is None or now - api_key.last_used_at >= LAST_USED_RESOLUTION:
            self._usage.record_use(api_key.id, now=now)
        return api_key, user
