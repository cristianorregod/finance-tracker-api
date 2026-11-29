"""SQLAlchemy persistence for fund links, and the ledger queries behind fund figures."""

from collections.abc import Sequence
from datetime import date, datetime

from sqlalchemy import (
    CheckConstraint,
    Date,
    ForeignKey,
    and_,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.orm import Mapped, Session, aliased, mapped_column

from app.accounts.domain import AccountType
from app.accounts.infrastructure import AccountModel
from app.core.db import Base, UTCDateTime
from app.funds.domain import FundEntry, FundLink, LinkedSpending, LinkWindow
from app.transactions.domain import TransactionKind
from app.transactions.infrastructure import TransactionEntryModel, TransactionModel

_SPENDING = (TransactionKind.EXPENSE.value, TransactionKind.REFUND.value)


class FundCategoryModel(Base):
    __tablename__ = "fund_categories"
    __table_args__ = (CheckConstraint("ends_on IS NULL OR starts_on <= ends_on", name="dates"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), index=True
    )
    category_id: Mapped[int] = mapped_column(
        ForeignKey("categories.id", ondelete="RESTRICT"), index=True
    )
    starts_on: Mapped[date] = mapped_column(Date())
    ends_on: Mapped[date | None] = mapped_column(Date())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


def _to_link(row: FundCategoryModel) -> FundLink:
    return FundLink(
        id=row.id,
        account_id=row.account_id,
        category_id=row.category_id,
        starts_on=row.starts_on,
        ends_on=row.ends_on,
    )


_ORDER = (FundCategoryModel.starts_on, FundCategoryModel.id)


class SqlAlchemyFundLinkRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def list_for_account(self, account_id: int) -> list[FundLink]:
        query = (
            select(FundCategoryModel)
            .where(FundCategoryModel.account_id == account_id)
            .order_by(*_ORDER)
        )
        return [_to_link(row) for row in self._session.scalars(query)]

    def list_for_user(self, user_id: int) -> list[FundLink]:
        query = (
            select(FundCategoryModel).where(FundCategoryModel.user_id == user_id).order_by(*_ORDER)
        )
        return [_to_link(row) for row in self._session.scalars(query)]

    def add(
        self, user_id: int, *, account_id: int, category_id: int, starts_on: date, now: datetime
    ) -> FundLink:
        row = FundCategoryModel(
            user_id=user_id,
            account_id=account_id,
            category_id=category_id,
            starts_on=starts_on,
            ends_on=None,
            created_at=now,
            updated_at=now,
        )
        self._session.add(row)
        self._session.flush()
        return _to_link(row)

    def set_end(self, link_id: int, *, ends_on: date | None, now: datetime) -> None:
        row = self._session.get_one(FundCategoryModel, link_id)
        row.ends_on = ends_on
        row.updated_at = now
        self._session.flush()

    def delete(self, link_id: int) -> None:
        self._session.delete(self._session.get_one(FundCategoryModel, link_id))
        self._session.flush()

    def move_category(self, source_id: int, target_id: int, *, now: datetime) -> None:
        self._session.execute(
            update(FundCategoryModel)
            .where(FundCategoryModel.category_id == source_id)
            .values(category_id=target_id, updated_at=now)
        )

    def category_in_use(self, category_id: int) -> bool:
        query = select(FundCategoryModel.id).where(FundCategoryModel.category_id == category_id)
        return self._session.scalar(query.limit(1)) is not None

    def account_in_use(self, account_id: int) -> bool:
        query = select(FundCategoryModel.id).where(FundCategoryModel.account_id == account_id)
        return self._session.scalar(query.limit(1)) is not None


class SqlAlchemyFundLedger:
    def __init__(self, session: Session) -> None:
        self._session = session

    def fund_entries(self, account_id: int, until: date) -> list[FundEntry]:
        entry = aliased(TransactionEntryModel)
        other = aliased(TransactionEntryModel)
        other_account = aliased(AccountModel)
        query = (
            select(
                TransactionModel.occurred_on,
                TransactionModel.kind,
                entry.amount,
                other.account_id,
                other_account.type,
            )
            .join(TransactionModel, entry.transaction_id == TransactionModel.id)
            .outerjoin(
                other, and_(other.transaction_id == TransactionModel.id, other.id != entry.id)
            )
            .outerjoin(other_account, other_account.id == other.account_id)
            .where(entry.account_id == account_id, TransactionModel.occurred_on <= until)
            .order_by(TransactionModel.occurred_on, entry.id)
        )
        rows = self._session.execute(query)
        return [
            FundEntry(
                occurred_on=occurred_on,
                kind=TransactionKind(kind),
                amount=amount,
                counterpart_account_id=counterpart_id,
                counterpart_is_card=counterpart_type == AccountType.CREDIT_CARD.value,
            )
            for occurred_on, kind, amount, counterpart_id, counterpart_type in rows
        ]

    def linked_spending(
        self,
        user_id: int,
        windows: Sequence[LinkWindow],
        *,
        until: date,
        exclude_account_id: int,
    ) -> list[LinkedSpending]:
        if not windows:
            return []
        conditions = []
        for window in windows:
            bounds = [
                TransactionModel.category_id.in_(window.category_ids),
                TransactionModel.occurred_on >= window.starts_on,
            ]
            if window.ends_on is not None:
                bounds.append(TransactionModel.occurred_on <= window.ends_on)
            conditions.append(and_(*bounds))
        entry = TransactionEntryModel
        query = (
            select(TransactionModel.occurred_on, entry.account_id, func.sum(-entry.amount_base))
            .join(TransactionModel, entry.transaction_id == TransactionModel.id)
            .where(
                TransactionModel.user_id == user_id,
                TransactionModel.kind.in_(_SPENDING),
                TransactionModel.occurred_on <= until,
                entry.account_id != exclude_account_id,
                or_(*conditions),
            )
            .group_by(TransactionModel.occurred_on, entry.account_id)
        )
        return [
            LinkedSpending(occurred_on=occurred_on, account_id=account_id, amount=int(total))
            for occurred_on, account_id, total in self._session.execute(query)
        ]
