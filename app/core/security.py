"""Password hashing, JWT access tokens and opaque (refresh) token helpers."""

import hashlib
import secrets
import string
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import bcrypt
import jwt

from app.core.clock import Clock
from app.core.errors import AuthenticationError

# Cost factor for new hashes. Read at call time so tests can lower it for speed.
BCRYPT_ROUNDS = 12
# bcrypt only uses the first 72 bytes of a password.
BCRYPT_MAX_PASSWORD_BYTES = 72

JWT_ALGORITHM = "HS256"
ACCESS_TOKEN_TYPE = "access"
_REQUIRED_ACCESS_CLAIMS = ["sub", "role", "type", "iat", "exp"]
INVALID_ACCESS_TOKEN_MESSAGE = "Invalid or expired access token"

# API keys look like `ftk_<prefix>_<secret>`. The marker tells them apart from JWTs (and makes
# leaked keys easy to spot); the prefix is public and identifies the key in listings.
API_KEY_MARKER = "ftk_"
API_KEY_PREFIX_LENGTH = 8
_API_KEY_PREFIX_ALPHABET = string.ascii_lowercase + string.digits
# 32 random bytes: enough entropy for a fast hash (SHA-256) to be safe at rest.
_API_KEY_SECRET_BYTES = 32


def hash_password(password: str) -> str:
    encoded = password.encode("utf-8")
    if len(encoded) > BCRYPT_MAX_PASSWORD_BYTES:
        raise ValueError(f"Passwords over {BCRYPT_MAX_PASSWORD_BYTES} bytes are not supported")
    return bcrypt.hashpw(encoded, bcrypt.gensalt(rounds=BCRYPT_ROUNDS)).decode("ascii")


def verify_password(password: str, password_hash: str) -> bool:
    # Truncating mirrors how legacy bcrypt (<5) hashed long passwords, so those still verify.
    candidate = password.encode("utf-8")[:BCRYPT_MAX_PASSWORD_BYTES]
    try:
        return bcrypt.checkpw(candidate, password_hash.encode("utf-8"))
    except ValueError:
        # Malformed stored hash: treat as a failed verification, never as a server error.
        return False


def generate_opaque_token() -> str:
    """Random, URL-safe token for refresh tokens."""
    return secrets.token_urlsafe(48)


def generate_api_key() -> tuple[str, str]:
    """A new API key and its public prefix: ``("ab12cd34", "ftk_ab12cd34_<secret>")``."""
    prefix = "".join(secrets.choice(_API_KEY_PREFIX_ALPHABET) for _ in range(API_KEY_PREFIX_LENGTH))
    return prefix, f"{API_KEY_MARKER}{prefix}_{secrets.token_urlsafe(_API_KEY_SECRET_BYTES)}"


def is_api_key(token: str) -> bool:
    return token.startswith(API_KEY_MARKER)


def hash_token(token: str) -> str:
    """SHA-256 hex digest used to store opaque tokens without keeping the raw value."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class AccessTokenClaims:
    user_id: int
    role: str
    issued_at: datetime
    expires_at: datetime


class AccessTokenCodec:
    """Issues and validates HS256 JWT access tokens using the injected clock for time."""

    def __init__(self, *, secret: str, ttl: timedelta, clock: Clock) -> None:
        self._secret = secret
        self._ttl = ttl
        self._clock = clock

    @property
    def ttl_seconds(self) -> int:
        return int(self._ttl.total_seconds())

    def encode(self, *, user_id: int, role: str) -> str:
        issued_at = int(self._clock.now().timestamp())
        payload = {
            "sub": str(user_id),
            "role": role,
            "type": ACCESS_TOKEN_TYPE,
            "iat": issued_at,
            "exp": issued_at + self.ttl_seconds,
        }
        return jwt.encode(payload, self._secret, algorithm=JWT_ALGORITHM)

    def decode(self, token: str) -> AccessTokenClaims:
        try:
            # Time-based checks are done below against the injected clock, not PyJWT's.
            payload = jwt.decode(
                token,
                self._secret,
                algorithms=[JWT_ALGORITHM],
                options={
                    "require": _REQUIRED_ACCESS_CLAIMS,
                    "verify_exp": False,
                    "verify_iat": False,
                    "verify_nbf": False,
                },
            )
        except jwt.PyJWTError as exc:
            raise AuthenticationError(INVALID_ACCESS_TOKEN_MESSAGE) from exc

        subject, role = payload.get("sub"), payload.get("role")
        issued_at, expires_at = payload.get("iat"), payload.get("exp")
        if (
            payload.get("type") != ACCESS_TOKEN_TYPE
            or not isinstance(subject, str)
            or not subject.isdigit()
            or not isinstance(role, str)
            or not isinstance(issued_at, int)
            or not isinstance(expires_at, int)
        ):
            raise AuthenticationError(INVALID_ACCESS_TOKEN_MESSAGE)
        if expires_at <= self._clock.now().timestamp():
            raise AuthenticationError(INVALID_ACCESS_TOKEN_MESSAGE)

        return AccessTokenClaims(
            user_id=int(subject),
            role=role,
            issued_at=datetime.fromtimestamp(issued_at, UTC),
            expires_at=datetime.fromtimestamp(expires_at, UTC),
        )
