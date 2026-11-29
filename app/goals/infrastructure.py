"""SQLAlchemy persistence for goals and the transfer query behind contributions."""

from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    String,
    func,
    select,
    text,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.core.db import Base, UTCDateTime
from app.core.errors import ConflictError
from app.goals.domain import Goal, GoalValues
from app.transactions.domain import TransactionKind
from app.transactions.infrastructure import TransactionEntryModel, TransactionModel


class GoalModel(Base):
    __tablename__ = "goals"
    __table_args__ = (
        CheckConstraint("target_amount > 0", name="target_amount_positive"),
        # At most one active goal per account.
        Index(
            "uq_goals_active_account",
            "account_id",
            unique=True,
            sqlite_where=text("is_archived = 0"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(60))
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id", ondelete="RESTRICT"))
    # Minor units of the account currency.
    target_amount: Mapped[int] = mapped_column(BigInteger())
    target_date: Mapped[date | None] = mapped_column(Date())
    is_archived: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


def _to_goal(row: GoalModel) -> Goal:
    return Goal(
        id=row.id,
        user_id=row.user_id,
        name=row.name,
        account_id=row.account_id,
        target_amount=row.target_amount,
        target_date=row.target_date,
        is_archived=row.is_archived,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _apply(row: GoalModel, values: GoalValues) -> None:
    row.name = values.name
    row.account_id = values.account_id
    row.target_amount = values.target_amount
    row.target_date = values.target_date


class SqlAlchemyGoalRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get(self, user_id: int, goal_id: int) -> Goal | None:
        row = self._session.scalar(
            select(GoalModel).where(GoalModel.id == goal_id, GoalModel.user_id == user_id)
        )
        return _to_goal(row) if row is not None else None

    def list(self, user_id: int, *, include_archived: bool) -> list[Goal]:
        query = select(GoalModel).where(GoalModel.user_id == user_id)
        if not include_archived:
            query = query.where(GoalModel.is_archived.is_(False))
        query = query.order_by(GoalModel.is_archived, GoalModel.target_date, GoalModel.id)
        return [_to_goal(row) for row in self._session.scalars(query)]

    def active_for_account(self, account_id: int) -> Goal | None:
        row = self._session.scalar(
            select(GoalModel).where(
                GoalModel.account_id == account_id, GoalModel.is_archived.is_(False)
            )
        )
        return _to_goal(row) if row is not None else None

    def add(self, user_id: int, values: GoalValues, *, now: datetime) -> Goal:
        row = GoalModel(user_id=user_id, is_archived=False, created_at=now, updated_at=now)
        _apply(row, values)
        self._session.add(row)
        self._flush()
        return _to_goal(row)

    def update(self, goal_id: int, values: GoalValues, *, now: datetime) -> Goal:
        row = self._session.get_one(GoalModel, goal_id)
        _apply(row, values)
        row.updated_at = now
        self._flush()
        return _to_goal(row)

    def archive(self, goal_id: int, *, now: datetime) -> Goal:
        row = self._session.get_one(GoalModel, goal_id)
        row.is_archived = True
        row.updated_at = now
        self._session.flush()
        return _to_goal(row)

    def delete(self, goal_id: int) -> None:
        self._session.delete(self._session.get_one(GoalModel, goal_id))
        self._session.flush()

    def account_in_use(self, account_id: int) -> bool:
        query = select(GoalModel.id).where(GoalModel.account_id == account_id)
        return self._session.scalar(query.limit(1)) is not None

    def _flush(self) -> None:
        try:
            self._session.flush()
        except IntegrityError as exc:
            # Lost a race against a concurrent goal on the same account.
            raise ConflictError("This account already has an active goal") from exc


class SqlAlchemyTransferReader:
    def __init__(self, session: Session) -> None:
        self._session = session

    def net_transfers(self, account_ids: list[int], start: date, end: date) -> dict[int, int]:
        if not account_ids:
            return {}
        entry = TransactionEntryModel
        query = (
            select(entry.account_id, func.sum(entry.amount))
            .join(TransactionModel, entry.transaction_id == TransactionModel.id)
            .where(
                entry.account_id.in_(account_ids),
                TransactionModel.kind == TransactionKind.TRANSFER.value,
                TransactionModel.occurred_on >= start,
                TransactionModel.occurred_on <= end,
            )
            .group_by(entry.account_id)
        )
        return {account_id: int(total) for account_id, total in self._session.execute(query)}
