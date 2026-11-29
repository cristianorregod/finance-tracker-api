"""SQLAlchemy persistence for identity: table models and repository implementations."""

from datetime import datetime
from typing import cast

from sqlalchemy import CheckConstraint, CursorResult, ForeignKey, String, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column, sessionmaker

from app.core.db import Base, UTCDateTime
from app.core.errors import ConflictError
from app.currencies.domain import DEFAULT_BASE_CURRENCY
from app.identity.domain import ApiKey, RefreshToken, Role, Scope, User

_ROLE_VALUES = ", ".join(f"'{role.value}'" for role in Role)


class UserModel(Base):
    __tablename__ = "users"
    __table_args__ = (CheckConstraint(f"role IN ({_ROLE_VALUES})", name="role"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # Always stored lowercase (normalized by the service), so uniqueness is case-insensitive.
    email: Mapped[str] = mapped_column(String(320), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(16))
    timezone: Mapped[str] = mapped_column(String(64))
    base_currency: Mapped[str] = mapped_column(String(3), server_default=DEFAULT_BASE_CURRENCY.code)
    is_active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


class RefreshTokenModel(Base):
    __tablename__ = "refresh_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    family_id: Mapped[str] = mapped_column(String(36), index=True)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime())
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    replaced_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("refresh_tokens.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())


class ApiKeyModel(Base):
    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(60))
    prefix: Mapped[str] = mapped_column(String(8))
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    # Space-separated, e.g. "transactions:write reports:read".
    scopes: Mapped[str] = mapped_column(String(200))
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())


def _to_user(row: UserModel) -> User:
    return User(
        id=row.id,
        email=row.email,
        name=row.name,
        password_hash=row.password_hash,
        role=Role(row.role),
        timezone=row.timezone,
        base_currency=row.base_currency,
        is_active=row.is_active,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _to_refresh_token(row: RefreshTokenModel) -> RefreshToken:
    return RefreshToken(
        id=row.id,
        user_id=row.user_id,
        token_hash=row.token_hash,
        family_id=row.family_id,
        expires_at=row.expires_at,
        revoked_at=row.revoked_at,
        replaced_by_id=row.replaced_by_id,
        created_at=row.created_at,
    )


class SqlAlchemyUserRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get_by_id(self, user_id: int) -> User | None:
        row = self._session.get(UserModel, user_id)
        return _to_user(row) if row is not None else None

    def list_ids(self) -> list[int]:
        return list(self._session.scalars(select(UserModel.id).order_by(UserModel.id)))

    def get_by_email(self, email: str) -> User | None:
        row = self._session.scalar(select(UserModel).where(UserModel.email == email))
        return _to_user(row) if row is not None else None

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
        row = UserModel(
            email=email,
            name=name,
            password_hash=password_hash,
            role=role.value,
            timezone=timezone,
            base_currency=base_currency,
            is_active=True,
            created_at=now,
            updated_at=now,
        )
        self._session.add(row)
        try:
            self._session.flush()
        except IntegrityError as exc:
            # Lost a race against a concurrent insert of the same email.
            raise ConflictError("A user with this email already exists") from exc
        return _to_user(row)


class SqlAlchemyRefreshTokenRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def add(
        self,
        *,
        user_id: int,
        token_hash: str,
        family_id: str,
        expires_at: datetime,
        now: datetime,
    ) -> RefreshToken:
        row = RefreshTokenModel(
            user_id=user_id,
            token_hash=token_hash,
            family_id=family_id,
            expires_at=expires_at,
            created_at=now,
        )
        self._session.add(row)
        self._session.flush()
        return _to_refresh_token(row)

    def get_by_hash(self, token_hash: str) -> RefreshToken | None:
        row = self._session.scalar(
            select(RefreshTokenModel).where(RefreshTokenModel.token_hash == token_hash)
        )
        return _to_refresh_token(row) if row is not None else None

    def mark_replaced(self, token_id: int, *, replaced_by_id: int, revoked_at: datetime) -> bool:
        # Conditional update: only one request can rotate a given token.
        result = self._session.execute(
            update(RefreshTokenModel)
            .where(RefreshTokenModel.id == token_id, RefreshTokenModel.revoked_at.is_(None))
            .values(revoked_at=revoked_at, replaced_by_id=replaced_by_id)
        )
        return cast(CursorResult, result).rowcount == 1

    def revoke_family(self, family_id: str, *, revoked_at: datetime) -> int:
        result = self._session.execute(
            update(RefreshTokenModel)
            .where(
                RefreshTokenModel.family_id == family_id,
                RefreshTokenModel.revoked_at.is_(None),
            )
            .values(revoked_at=revoked_at)
        )
        return cast(CursorResult, result).rowcount


def _to_api_key(row: ApiKeyModel) -> ApiKey:
    return ApiKey(
        id=row.id,
        user_id=row.user_id,
        name=row.name,
        prefix=row.prefix,
        key_hash=row.key_hash,
        scopes=tuple(Scope(value) for value in row.scopes.split()),
        expires_at=row.expires_at,
        revoked_at=row.revoked_at,
        last_used_at=row.last_used_at,
        created_at=row.created_at,
    )


class SqlAlchemyApiKeyRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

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
    ) -> ApiKey:
        row = ApiKeyModel(
            user_id=user_id,
            name=name,
            prefix=prefix,
            key_hash=key_hash,
            scopes=" ".join(scope.value for scope in scopes),
            expires_at=expires_at,
            created_at=now,
        )
        self._session.add(row)
        self._session.flush()
        return _to_api_key(row)

    def get(self, user_id: int, key_id: int) -> ApiKey | None:
        row = self._session.scalar(
            select(ApiKeyModel).where(ApiKeyModel.id == key_id, ApiKeyModel.user_id == user_id)
        )
        return _to_api_key(row) if row is not None else None

    def get_by_hash(self, key_hash: str) -> ApiKey | None:
        row = self._session.scalar(select(ApiKeyModel).where(ApiKeyModel.key_hash == key_hash))
        return _to_api_key(row) if row is not None else None

    def list_unrevoked(self, user_id: int) -> list[ApiKey]:
        query = (
            select(ApiKeyModel)
            .where(ApiKeyModel.user_id == user_id, ApiKeyModel.revoked_at.is_(None))
            .order_by(ApiKeyModel.created_at.desc(), ApiKeyModel.id.desc())
        )
        return [_to_api_key(row) for row in self._session.scalars(query)]

    def revoke(self, key_id: int, *, now: datetime) -> None:
        self._session.execute(
            update(ApiKeyModel)
            .where(ApiKeyModel.id == key_id, ApiKeyModel.revoked_at.is_(None))
            .values(revoked_at=now)
        )

    def touch(self, key_id: int, *, now: datetime) -> None:
        self._session.execute(
            update(ApiKeyModel).where(ApiKeyModel.id == key_id).values(last_used_at=now)
        )


class SqlAlchemyApiKeyUsage:
    """``ApiKeyUsage`` in a short transaction of its own, committed right away."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def record_use(self, key_id: int, *, now: datetime) -> None:
        with self._session_factory() as session:
            SqlAlchemyApiKeyRepository(session).touch(key_id, now=now)
            session.commit()
