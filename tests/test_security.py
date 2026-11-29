from datetime import timedelta

import bcrypt
import jwt
import pytest

from app.core.errors import AuthenticationError
from app.core.security import (
    AccessTokenCodec,
    generate_opaque_token,
    hash_password,
    hash_token,
    verify_password,
)
from tests.support import FROZEN_NOW, TEST_JWT_SECRET, FrozenClock


@pytest.fixture
def codec(clock: FrozenClock) -> AccessTokenCodec:
    return AccessTokenCodec(secret=TEST_JWT_SECRET, ttl=timedelta(minutes=15), clock=clock)


def test_password_hash_roundtrip() -> None:
    password_hash = hash_password("s3cret-password")

    assert password_hash != "s3cret-password"
    assert verify_password("s3cret-password", password_hash)
    assert not verify_password("wrong-password", password_hash)


def test_legacy_bcrypt_hashes_still_verify() -> None:
    legacy_hash = bcrypt.hashpw(b"legacy-password", bcrypt.gensalt(rounds=4)).decode()

    assert verify_password("legacy-password", legacy_hash)


def test_malformed_hash_fails_verification_without_raising() -> None:
    assert not verify_password("anything", "not-a-bcrypt-hash")


def test_access_token_roundtrip(codec: AccessTokenCodec) -> None:
    token = codec.encode(user_id=42, role="ADMIN")

    claims = codec.decode(token)

    assert claims.user_id == 42
    assert claims.role == "ADMIN"
    assert claims.issued_at == FROZEN_NOW
    assert claims.expires_at == FROZEN_NOW + timedelta(minutes=15)
    assert codec.ttl_seconds == 900


def test_expired_access_token_is_rejected(codec: AccessTokenCodec, clock: FrozenClock) -> None:
    token = codec.encode(user_id=1, role="USER")

    clock.advance(minutes=14, seconds=59)
    codec.decode(token)

    clock.advance(seconds=1)
    with pytest.raises(AuthenticationError):
        codec.decode(token)


def test_token_with_wrong_type_is_rejected(codec: AccessTokenCodec) -> None:
    now = int(FROZEN_NOW.timestamp())
    token = jwt.encode(
        {"sub": "1", "role": "USER", "type": "refresh", "iat": now, "exp": now + 900},
        TEST_JWT_SECRET,
        algorithm="HS256",
    )

    with pytest.raises(AuthenticationError):
        codec.decode(token)


def test_tampered_token_is_rejected(codec: AccessTokenCodec) -> None:
    header, payload, signature = codec.encode(user_id=1, role="USER").split(".")
    forged_payload = jwt.utils.base64url_encode(
        b'{"sub":"1","role":"ADMIN","type":"access","iat":0,"exp":9999999999}'
    ).decode()

    with pytest.raises(AuthenticationError):
        codec.decode(f"{header}.{forged_payload}.{signature}")


def test_token_signed_with_another_secret_is_rejected(
    codec: AccessTokenCodec, clock: FrozenClock
) -> None:
    other = AccessTokenCodec(secret="x" * 48, ttl=timedelta(minutes=15), clock=clock)

    with pytest.raises(AuthenticationError):
        codec.decode(other.encode(user_id=1, role="USER"))


def test_unsigned_token_is_rejected(codec: AccessTokenCodec) -> None:
    now = int(FROZEN_NOW.timestamp())
    token = jwt.encode(
        {"sub": "1", "role": "ADMIN", "type": "access", "iat": now, "exp": now + 900},
        key=None,
        algorithm="none",
    )

    with pytest.raises(AuthenticationError):
        codec.decode(token)


def test_opaque_tokens_are_random_and_hashed_with_sha256() -> None:
    first, second = generate_opaque_token(), generate_opaque_token()

    assert first != second
    assert len(first) >= 64
    assert hash_token(first) == hash_token(first)
    assert hash_token(first) != hash_token(second)
    assert len(hash_token(first)) == 64
