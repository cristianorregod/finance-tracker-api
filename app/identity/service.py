"""Identity use cases. Pure Python: depends only on ports, security helpers and the clock."""

import re
import uuid
from datetime import timedelta
from typing import NoReturn

from app.core.clock import Clock, is_valid_timezone
from app.core.errors import AuthenticationError, ConflictError, DomainValidationError
from app.core.security import (
    BCRYPT_MAX_PASSWORD_BYTES,
    AccessTokenCodec,
    generate_opaque_token,
    hash_password,
    hash_token,
    verify_password,
)
from app.currencies.domain import DEFAULT_BASE_CURRENCY
from app.identity.domain import (
    RefreshToken,
    RefreshTokenRepository,
    Role,
    TokenPair,
    UnitOfWork,
    User,
    UserProvisioner,
    UserRepository,
)

INVALID_CREDENTIALS_MESSAGE = "Invalid email or password"
INVALID_REFRESH_TOKEN_MESSAGE = "Invalid or expired refresh token"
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
