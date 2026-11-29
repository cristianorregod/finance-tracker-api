"""SQLAlchemy persistence for quick entries: stored idempotent responses and the ledger
history the parser learns from."""

from datetime import datetime

from sqlalchemy import ForeignKey, String, Text, UniqueConstraint, delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.core.db import Base, UTCDateTime
from app.core.errors import ConflictError
from app.quick_entries.domain import PastEntry, StoredResponse
from app.transactions.domain import TransactionKind
from app.transactions.infrastructure import TransactionEntryModel, TransactionModel


class IdempotencyKeyModel(Base):
    __tablename__ = "idempotency_keys"
    __table_args__ = (
        UniqueConstraint("user_id", "scope", "key", name="uq_idempotency_keys_user_id_scope_key"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    # The endpoint the key belongs to, e.g. "quick-entries".
    scope: Mapped[str] = mapped_column(String(40))
    key: Mapped[str] = mapped_column(String(255))
    # SHA-256 of the request body, to reject a key reused with a different request.
    request_hash: Mapped[str] = mapped_column(String(64))
    status_code: Mapped[int]
    response_body: Mapped[str] = mapped_column(Text())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)


class SqlAlchemyIdempotencyStore:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get(self, user_id: int, scope: str, key: str) -> StoredResponse | None:
        row = self._session.scalar(
            select(IdempotencyKeyModel).where(
                IdempotencyKeyModel.user_id == user_id,
                IdempotencyKeyModel.scope == scope,
                IdempotencyKeyModel.key == key,
            )
        )
        if row is None:
            return None
        return StoredResponse(
            id=row.id,
            request_hash=row.request_hash,
            status_code=row.status_code,
            body=row.response_body,
            expires_at=row.expires_at,
        )

    def add(
        self,
        *,
        user_id: int,
        scope: str,
        key: str,
        request_hash: str,
        status_code: int,
        body: str,
        expires_at: datetime,
        now: datetime,
    ) -> None:
        self._session.add(
            IdempotencyKeyModel(
                user_id=user_id,
                scope=scope,
                key=key,
                request_hash=request_hash,
                status_code=status_code,
                response_body=body,
                created_at=now,
                expires_at=expires_at,
            )
        )
        try:
            self._session.flush()
        except IntegrityError as exc:
            # A concurrent request with the same key committed first; this one rolls back.
            raise ConflictError(
                "A request with this Idempotency-Key is already being processed; retry it"
            ) from exc

    def delete_expired(self, now: datetime) -> None:
        self._session.execute(
            delete(IdempotencyKeyModel).where(IdempotencyKeyModel.expires_at <= now)
        )


class SqlAlchemyQuickEntryHistory:
    def __init__(self, session: Session) -> None:
        self._session = session

    def recent_categorized(self, user_id: int, *, limit: int) -> list[PastEntry]:
        query = (
            select(
                TransactionModel.description,
                TransactionModel.payee,
                TransactionModel.category_id,
            )
            .where(TransactionModel.user_id == user_id, TransactionModel.category_id.is_not(None))
            .order_by(TransactionModel.occurred_on.desc(), TransactionModel.id.desc())
            .limit(limit)
        )
        return [
            PastEntry(description=description, payee=payee, category_id=category_id)
            for description, payee, category_id in self._session.execute(query)
        ]

    def recent_account_ids(self, user_id: int, kind: TransactionKind, *, limit: int) -> list[int]:
        query = (
            select(TransactionEntryModel.account_id)
            .join(TransactionModel, TransactionEntryModel.transaction_id == TransactionModel.id)
            .where(TransactionModel.user_id == user_id, TransactionModel.kind == kind.value)
            .order_by(TransactionModel.id.desc())
            .limit(limit)
        )
        return list(self._session.scalars(query))
