"""SQLAlchemy persistence for budget settings, periods and lines."""

from collections.abc import Sequence
from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    ForeignKey,
    String,
    UniqueConstraint,
    select,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.budgets.domain import (
    MAX_FIXED_RAMP_DAYS,
    MAX_START_DAY,
    BudgetLine,
    BudgetSettings,
    LineBehavior,
    Period,
)
from app.core.db import Base, UTCDateTime
from app.core.errors import ConflictError

_BEHAVIOR_VALUES = ", ".join(f"'{behavior.value}'" for behavior in LineBehavior)


class BudgetSettingsModel(Base):
    __tablename__ = "budget_settings"
    __table_args__ = (
        CheckConstraint(f"start_day BETWEEN 1 AND {MAX_START_DAY}", name="start_day"),
        CheckConstraint(
            f"fixed_ramp_days BETWEEN 1 AND {MAX_FIXED_RAMP_DAYS}", name="fixed_ramp_days"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), unique=True)
    start_day: Mapped[int]
    fixed_ramp_days: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


class BudgetPeriodModel(Base):
    __tablename__ = "budget_periods"
    __table_args__ = (
        # Also serves as the index for per-user lookups by date.
        UniqueConstraint("user_id", "starts_on", name="uq_budget_periods_user_id_starts_on"),
        CheckConstraint("starts_on <= ends_on", name="dates"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    starts_on: Mapped[date] = mapped_column(Date())
    ends_on: Mapped[date] = mapped_column(Date())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


class BudgetLineModel(Base):
    __tablename__ = "budget_lines"
    __table_args__ = (
        UniqueConstraint("period_id", "category_id", name="uq_budget_lines_period_id_category_id"),
        CheckConstraint("amount > 0", name="amount_positive"),
        CheckConstraint(f"behavior IN ({_BEHAVIOR_VALUES})", name="behavior"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    period_id: Mapped[int] = mapped_column(ForeignKey("budget_periods.id", ondelete="CASCADE"))
    category_id: Mapped[int] = mapped_column(
        ForeignKey("categories.id", ondelete="RESTRICT"), index=True
    )
    # Minor units of the user's base currency.
    amount: Mapped[int] = mapped_column(BigInteger())
    behavior: Mapped[str] = mapped_column(String(16))
    rollover: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


def _to_period(row: BudgetPeriodModel) -> Period:
    return Period(starts_on=row.starts_on, ends_on=row.ends_on, id=row.id)


def _to_line(row: BudgetLineModel) -> BudgetLine:
    return BudgetLine(
        category_id=row.category_id,
        amount=row.amount,
        behavior=LineBehavior(row.behavior),
        rollover=row.rollover,
    )


class SqlAlchemyBudgetSettingsRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get(self, user_id: int) -> BudgetSettings | None:
        row = self._row(user_id)
        if row is None:
            return None
        return BudgetSettings(start_day=row.start_day, fixed_ramp_days=row.fixed_ramp_days)

    def save(self, user_id: int, settings: BudgetSettings, *, now: datetime) -> None:
        row = self._row(user_id)
        if row is None:
            row = BudgetSettingsModel(user_id=user_id, created_at=now)
            self._session.add(row)
        row.start_day = settings.start_day
        row.fixed_ramp_days = settings.fixed_ramp_days
        row.updated_at = now
        self._session.flush()

    def _row(self, user_id: int) -> BudgetSettingsModel | None:
        return self._session.scalar(
            select(BudgetSettingsModel).where(BudgetSettingsModel.user_id == user_id)
        )


class SqlAlchemyBudgetPeriodRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def containing(self, user_id: int, on: date) -> Period | None:
        row = self._session.scalar(
            select(BudgetPeriodModel).where(
                BudgetPeriodModel.user_id == user_id,
                BudgetPeriodModel.starts_on <= on,
                BudgetPeriodModel.ends_on >= on,
            )
        )
        return _to_period(row) if row is not None else None

    def last_ending_before(self, user_id: int, on: date) -> Period | None:
        row = self._session.scalar(
            select(BudgetPeriodModel)
            .where(BudgetPeriodModel.user_id == user_id, BudgetPeriodModel.ends_on < on)
            .order_by(BudgetPeriodModel.starts_on.desc())
            .limit(1)
        )
        return _to_period(row) if row is not None else None

    def first_starting_after(self, user_id: int, on: date) -> Period | None:
        row = self._session.scalar(
            select(BudgetPeriodModel)
            .where(BudgetPeriodModel.user_id == user_id, BudgetPeriodModel.starts_on > on)
            .order_by(BudgetPeriodModel.starts_on)
            .limit(1)
        )
        return _to_period(row) if row is not None else None

    def add(self, user_id: int, *, starts_on: date, ends_on: date, now: datetime) -> Period:
        row = BudgetPeriodModel(
            user_id=user_id, starts_on=starts_on, ends_on=ends_on, created_at=now, updated_at=now
        )
        self._session.add(row)
        try:
            self._session.flush()
        except IntegrityError as exc:
            # Lost a race against a concurrent first edit of the same period.
            raise ConflictError("This budget period was just saved; try again") from exc
        return _to_period(row)

    def lines(self, period_id: int) -> list[BudgetLine]:
        rows = self._session.scalars(
            select(BudgetLineModel)
            .where(BudgetLineModel.period_id == period_id)
            .order_by(BudgetLineModel.id)
        )
        return [_to_line(row) for row in rows]

    def save_lines(
        self, user_id: int, period_id: int, lines: Sequence[BudgetLine], *, now: datetime
    ) -> None:
        existing = {
            row.category_id: row
            for row in self._session.scalars(
                select(BudgetLineModel).where(BudgetLineModel.period_id == period_id)
            )
        }
        wanted = {line.category_id: line for line in lines}
        for category_id, row in existing.items():
            if category_id not in wanted:
                self._session.delete(row)
        self._session.flush()
        for category_id, line in wanted.items():
            row = existing.get(category_id)
            if row is None:
                row = BudgetLineModel(
                    user_id=user_id, period_id=period_id, category_id=category_id, created_at=now
                )
                self._session.add(row)
            elif _to_line(row) == line:
                continue
            row.amount = line.amount
            row.behavior = line.behavior.value
            row.rollover = line.rollover
            row.updated_at = now
        self._session.flush()

    def saved_period_ids(self, user_id: int) -> list[int]:
        return list(
            self._session.scalars(
                select(BudgetPeriodModel.id)
                .where(BudgetPeriodModel.user_id == user_id)
                .order_by(BudgetPeriodModel.starts_on)
            )
        )

    def category_in_use(self, category_id: int) -> bool:
        query = select(BudgetLineModel.id).where(BudgetLineModel.category_id == category_id)
        return self._session.scalar(query.limit(1)) is not None
