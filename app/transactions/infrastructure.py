"""SQLAlchemy persistence for transactions and entries, plus the ledger-usage adapters that
accounts and categories depend on."""

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import cast

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    CursorResult,
    Date,
    ForeignKey,
    Index,
    String,
    Text,
    and_,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship

from app.accounts.infrastructure import AccountModel
from app.core.clock import Clock
from app.core.db import Base, UTCDateTime
from app.transactions.domain import (
    CATEGORIZED_KINDS,
    Cursor,
    Entry,
    Transaction,
    TransactionDraft,
    TransactionFilters,
    TransactionKind,
    TransactionSource,
)

_KIND_VALUES = ", ".join(f"'{kind.value}'" for kind in TransactionKind)
_CATEGORIZED_VALUES = ", ".join(f"'{kind.value}'" for kind in sorted(CATEGORIZED_KINDS))
_SOURCE_VALUES = ", ".join(f"'{source.value}'" for source in TransactionSource)


class TransactionModel(Base):
    __tablename__ = "transactions"
    __table_args__ = (
        CheckConstraint(f"kind IN ({_KIND_VALUES})", name="kind"),
        CheckConstraint(f"source IN ({_SOURCE_VALUES})", name="source"),
        # Income, expenses and refunds need a category; transfers and adjustments have none.
        CheckConstraint(
            f"(kind IN ({_CATEGORIZED_VALUES})) = (category_id IS NOT NULL)", name="category"
        ),
        # Listing order: date desc, id desc.
        Index("ix_transactions_user_id_occurred_on", "user_id", "occurred_on", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(16))
    occurred_on: Mapped[date] = mapped_column(Date())
    description: Mapped[str] = mapped_column(String(120))
    payee: Mapped[str | None] = mapped_column(String(120))
    notes: Mapped[str | None] = mapped_column(Text())
    category_id: Mapped[int | None] = mapped_column(
        ForeignKey("categories.id", ondelete="RESTRICT"), index=True
    )
    group_id: Mapped[str | None] = mapped_column(String(36), index=True)
    source: Mapped[str] = mapped_column(String(16))
    source_ref: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())

    entries: Mapped[list["TransactionEntryModel"]] = relationship(
        back_populates="transaction",
        cascade="all, delete-orphan",
        order_by="TransactionEntryModel.id",
        lazy="selectin",
    )


class TransactionEntryModel(Base):
    __tablename__ = "transaction_entries"
    __table_args__ = (CheckConstraint("amount <> 0", name="amount_not_zero"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    transaction_id: Mapped[int] = mapped_column(
        ForeignKey("transactions.id", ondelete="CASCADE"), index=True
    )
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), index=True
    )
    # Signed minor units in the account currency, and in the user's base currency.
    amount: Mapped[int] = mapped_column(BigInteger())
    amount_base: Mapped[int] = mapped_column(BigInteger())

    transaction: Mapped[TransactionModel] = relationship(back_populates="entries")
    account: Mapped[AccountModel] = relationship(lazy="joined", innerjoin=True, viewonly=True)


def _to_transaction(row: TransactionModel) -> Transaction:
    return Transaction(
        id=row.id,
        user_id=row.user_id,
        kind=TransactionKind(row.kind),
        occurred_on=row.occurred_on,
        description=row.description,
        payee=row.payee,
        notes=row.notes,
        category_id=row.category_id,
        group_id=row.group_id,
        source=TransactionSource(row.source),
        source_ref=row.source_ref,
        entries=tuple(
            Entry(
                id=entry.id,
                account_id=entry.account_id,
                currency=entry.account.currency,
                amount=entry.amount,
                amount_base=entry.amount_base,
            )
            for entry in row.entries
        ),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _apply(row: TransactionModel, draft: TransactionDraft) -> None:
    row.kind = draft.kind.value
    row.occurred_on = draft.occurred_on
    row.description = draft.description
    row.payee = draft.payee
    row.notes = draft.notes
    row.category_id = draft.category_id
    row.source_ref = draft.source_ref
    row.entries = [
        TransactionEntryModel(
            account_id=entry.account_id, amount=entry.amount, amount_base=entry.amount_base
        )
        for entry in draft.entries
    ]


class SqlAlchemyTransactionRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get(self, user_id: int, transaction_id: int) -> Transaction | None:
        row = self._session.scalar(
            select(TransactionModel).where(
                TransactionModel.id == transaction_id, TransactionModel.user_id == user_id
            )
        )
        return _to_transaction(row) if row is not None else None

    def add(
        self,
        *,
        user_id: int,
        draft: TransactionDraft,
        source: TransactionSource,
        group_id: str | None,
        now: datetime,
    ) -> Transaction:
        row = TransactionModel(
            user_id=user_id,
            group_id=group_id,
            source=source.value,
            created_at=now,
            updated_at=now,
        )
        _apply(row, draft)
        self._session.add(row)
        self._session.flush()
        return self._reloaded(row)

    def replace(
        self, transaction_id: int, *, draft: TransactionDraft, now: datetime
    ) -> Transaction:
        row = self._session.get_one(TransactionModel, transaction_id)
        _apply(row, draft)
        row.updated_at = now
        self._session.flush()
        return self._reloaded(row)

    def delete(self, transaction_ids: Sequence[int]) -> None:
        rows = self._session.scalars(
            select(TransactionModel).where(TransactionModel.id.in_(transaction_ids))
        )
        for row in rows:
            self._session.delete(row)
        self._session.flush()

    def ids_in_group(self, user_id: int, group_id: str) -> list[int]:
        return list(
            self._session.scalars(
                select(TransactionModel.id).where(
                    TransactionModel.user_id == user_id, TransactionModel.group_id == group_id
                )
            )
        )

    def search(
        self, user_id: int, filters: TransactionFilters, *, after: Cursor | None, limit: int
    ) -> list[Transaction]:
        query = select(TransactionModel).where(TransactionModel.user_id == user_id)
        if filters.start is not None:
            query = query.where(TransactionModel.occurred_on >= filters.start)
        if filters.end is not None:
            query = query.where(TransactionModel.occurred_on <= filters.end)
        if filters.account_id is not None:
            query = query.where(
                TransactionModel.entries.any(TransactionEntryModel.account_id == filters.account_id)
            )
        if filters.category_ids is not None:
            query = query.where(TransactionModel.category_id.in_(filters.category_ids))
        if filters.kind is not None:
            query = query.where(TransactionModel.kind == filters.kind.value)
        if filters.text is not None:
            query = query.where(
                or_(
                    TransactionModel.description.icontains(filters.text, autoescape=True),
                    TransactionModel.payee.icontains(filters.text, autoescape=True),
                    TransactionModel.notes.icontains(filters.text, autoescape=True),
                )
            )
        if filters.min_amount_base is not None or filters.max_amount_base is not None:
            magnitude = func.abs(TransactionEntryModel.amount_base)
            bounds = []
            if filters.min_amount_base is not None:
                bounds.append(magnitude >= filters.min_amount_base)
            if filters.max_amount_base is not None:
                bounds.append(magnitude <= filters.max_amount_base)
            query = query.where(TransactionModel.entries.any(and_(*bounds)))
        if filters.group_id is not None:
            query = query.where(TransactionModel.group_id == filters.group_id)
        if after is not None:
            query = query.where(
                or_(
                    TransactionModel.occurred_on < after.occurred_on,
                    and_(
                        TransactionModel.occurred_on == after.occurred_on,
                        TransactionModel.id < after.id,
                    ),
                )
            )
        query = query.order_by(
            TransactionModel.occurred_on.desc(), TransactionModel.id.desc()
        ).limit(limit)
        return [_to_transaction(row) for row in self._session.scalars(query)]

    def with_entries_in_currency(
        self, currency: str, start: date, end: date | None
    ) -> list[Transaction]:
        query = select(TransactionModel).where(
            TransactionModel.occurred_on >= start,
            TransactionModel.entries.any(
                TransactionEntryModel.account.has(AccountModel.currency == currency)
            ),
        )
        if end is not None:
            query = query.where(TransactionModel.occurred_on <= end)
        query = query.order_by(TransactionModel.id)
        return [_to_transaction(row) for row in self._session.scalars(query)]

    def set_base_amounts(self, base_amounts: Mapping[int, int]) -> None:
        for entry_id, amount_base in base_amounts.items():
            self._session.execute(
                update(TransactionEntryModel)
                .where(TransactionEntryModel.id == entry_id)
                .values(amount_base=amount_base)
            )

    def _reloaded(self, row: TransactionModel) -> Transaction:
        # New entries only know their account id; load the account (for its currency).
        self._session.refresh(row, attribute_names=["entries"])
        return _to_transaction(row)


class SqlAlchemyAccountUsage:
    """Accounts' ``AccountUsage`` port."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def has_movements(self, account_id: int) -> bool:
        query = select(TransactionEntryModel.id).where(
            TransactionEntryModel.account_id == account_id
        )
        return self._session.scalar(query.limit(1)) is not None


class SqlAlchemyCategoryUsage:
    """Categories' ``CategoryUsage`` port."""

    def __init__(self, session: Session, clock: Clock) -> None:
        self._session = session
        self._clock = clock

    def is_in_use(self, category_id: int) -> bool:
        query = select(TransactionModel.id).where(TransactionModel.category_id == category_id)
        return self._session.scalar(query.limit(1)) is not None

    def reassign_movements(self, source_id: int, target_id: int) -> int:
        result = self._session.execute(
            update(TransactionModel)
            .where(TransactionModel.category_id == source_id)
            .values(category_id=target_id, updated_at=self._clock.now())
        )
        return cast(CursorResult, result).rowcount
