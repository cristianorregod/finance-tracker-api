"""SQLAlchemy persistence for accounts."""

from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    ForeignKey,
    String,
    UniqueConstraint,
    select,
    text,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.accounts.domain import Account, AccountType, AccountValues, normalize_name
from app.core.db import Base, UTCDateTime
from app.core.errors import ConflictError

_TYPE_VALUES = ", ".join(f"'{account_type.value}'" for account_type in AccountType)


class AccountModel(Base):
    __tablename__ = "accounts"
    __table_args__ = (
        # Also serves as the index for per-user queries.
        UniqueConstraint("user_id", "normalized_name", name="uq_accounts_user_id_normalized_name"),
        CheckConstraint(f"type IN ({_TYPE_VALUES})", name="type"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(60))
    # Case-folded name for case-insensitive uniqueness. Case folding can turn one character
    # into up to three, hence the wider column.
    normalized_name: Mapped[str] = mapped_column(String(180))
    type: Mapped[str] = mapped_column(String(20))
    currency: Mapped[str] = mapped_column(String(3))
    institution: Mapped[str | None] = mapped_column(String(80))
    icon: Mapped[str | None] = mapped_column(String(50))
    color: Mapped[str | None] = mapped_column(String(32))
    include_in_net_worth: Mapped[bool] = mapped_column(default=True)
    is_archived: Mapped[bool] = mapped_column(default=False)
    sort_order: Mapped[int] = mapped_column(default=0)
    credit_limit: Mapped[int | None] = mapped_column(BigInteger())
    statement_day: Mapped[int | None]
    payment_due_day: Mapped[int | None]
    # JSON list of normalized aliases, e.g. ["visa", "debito 1234"].
    aliases: Mapped[list[str]] = mapped_column(JSON(), default=list, server_default=text("'[]'"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


def _to_account(row: AccountModel) -> Account:
    return Account(
        id=row.id,
        user_id=row.user_id,
        name=row.name,
        type=AccountType(row.type),
        currency=row.currency,
        institution=row.institution,
        icon=row.icon,
        color=row.color,
        include_in_net_worth=row.include_in_net_worth,
        is_archived=row.is_archived,
        sort_order=row.sort_order,
        credit_limit=row.credit_limit,
        statement_day=row.statement_day,
        payment_due_day=row.payment_due_day,
        created_at=row.created_at,
        updated_at=row.updated_at,
        aliases=tuple(row.aliases or ()),
    )


def _apply(row: AccountModel, values: AccountValues) -> None:
    row.name = values.name
    row.normalized_name = normalize_name(values.name)
    row.type = values.type.value
    row.currency = values.currency
    row.institution = values.institution
    row.icon = values.icon
    row.color = values.color
    row.include_in_net_worth = values.include_in_net_worth
    row.sort_order = values.sort_order
    row.credit_limit = values.credit_limit
    row.statement_day = values.statement_day
    row.payment_due_day = values.payment_due_day
    row.aliases = list(values.aliases)


class SqlAlchemyAccountRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get(self, user_id: int, account_id: int) -> Account | None:
        row = self._session.scalar(
            select(AccountModel).where(
                AccountModel.id == account_id, AccountModel.user_id == user_id
            )
        )
        return _to_account(row) if row is not None else None

    def list(self, user_id: int, *, include_archived: bool) -> list[Account]:
        query = select(AccountModel).where(AccountModel.user_id == user_id)
        if not include_archived:
            query = query.where(AccountModel.is_archived.is_(False))
        query = query.order_by(
            AccountModel.sort_order, AccountModel.normalized_name, AccountModel.id
        )
        return [_to_account(row) for row in self._session.scalars(query)]

    def name_taken(self, user_id: int, name: str, *, exclude_id: int | None = None) -> bool:
        query = select(AccountModel.id).where(
            AccountModel.user_id == user_id,
            AccountModel.normalized_name == normalize_name(name),
        )
        if exclude_id is not None:
            query = query.where(AccountModel.id != exclude_id)
        return self._session.scalar(query.limit(1)) is not None

    def add(self, *, user_id: int, values: AccountValues, now: datetime) -> Account:
        row = AccountModel(user_id=user_id, is_archived=False, created_at=now, updated_at=now)
        _apply(row, values)
        self._session.add(row)
        self._flush()
        return _to_account(row)

    def update(self, account_id: int, *, values: AccountValues, now: datetime) -> Account:
        row = self._session.get_one(AccountModel, account_id)
        _apply(row, values)
        row.updated_at = now
        self._flush()
        return _to_account(row)

    def set_archived(self, account_id: int, *, archived: bool, now: datetime) -> Account:
        row = self._session.get_one(AccountModel, account_id)
        row.is_archived = archived
        row.updated_at = now
        self._session.flush()
        return _to_account(row)

    def delete(self, account_id: int) -> None:
        self._session.delete(self._session.get_one(AccountModel, account_id))
        self._session.flush()

    def _flush(self) -> None:
        try:
            self._session.flush()
        except IntegrityError as exc:
            # Lost a race against a concurrent write of the same name.
            raise ConflictError("An account with this name already exists") from exc
