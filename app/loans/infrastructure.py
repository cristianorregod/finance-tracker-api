"""SQLAlchemy persistence for loans and the ledger queries behind their verification."""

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
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.core.db import Base, UTCDateTime
from app.core.errors import ConflictError
from app.loans.domain import MAX_INSTALLMENTS, Loan, LoanValues
from app.transactions.domain import TransactionKind
from app.transactions.infrastructure import TransactionEntryModel, TransactionModel


class LoanModel(Base):
    __tablename__ = "loans"
    __table_args__ = (
        CheckConstraint("installment_amount > 0", name="installment_amount_positive"),
        CheckConstraint(
            f"installments_total BETWEEN 1 AND {MAX_INSTALLMENTS}", name="installments_total"
        ),
        # At most one active loan per category.
        Index(
            "uq_loans_active_category",
            "category_id",
            unique=True,
            sqlite_where=text("is_archived = 0"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(60))
    # Minor units of the user's base currency.
    installment_amount: Mapped[int] = mapped_column(BigInteger())
    installments_total: Mapped[int]
    first_due_on: Mapped[date] = mapped_column(Date())
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id", ondelete="RESTRICT"))
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), index=True
    )
    is_archived: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


def _to_loan(row: LoanModel) -> Loan:
    return Loan(
        id=row.id,
        user_id=row.user_id,
        name=row.name,
        installment_amount=row.installment_amount,
        installments_total=row.installments_total,
        first_due_on=row.first_due_on,
        category_id=row.category_id,
        account_id=row.account_id,
        is_archived=row.is_archived,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _apply(row: LoanModel, values: LoanValues) -> None:
    row.name = values.name
    row.installment_amount = values.installment_amount
    row.installments_total = values.installments_total
    row.first_due_on = values.first_due_on
    row.category_id = values.category_id
    row.account_id = values.account_id


class SqlAlchemyLoanRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get(self, user_id: int, loan_id: int) -> Loan | None:
        row = self._session.scalar(
            select(LoanModel).where(LoanModel.id == loan_id, LoanModel.user_id == user_id)
        )
        return _to_loan(row) if row is not None else None

    def list(self, user_id: int, *, include_archived: bool) -> list[Loan]:
        query = select(LoanModel).where(LoanModel.user_id == user_id)
        if not include_archived:
            query = query.where(LoanModel.is_archived.is_(False))
        query = query.order_by(LoanModel.is_archived, LoanModel.first_due_on, LoanModel.id)
        return [_to_loan(row) for row in self._session.scalars(query)]

    def active_for_category(self, category_id: int) -> Loan | None:
        row = self._session.scalar(
            select(LoanModel).where(
                LoanModel.category_id == category_id, LoanModel.is_archived.is_(False)
            )
        )
        return _to_loan(row) if row is not None else None

    def add(self, user_id: int, values: LoanValues, *, now: datetime) -> Loan:
        row = LoanModel(user_id=user_id, is_archived=False, created_at=now, updated_at=now)
        _apply(row, values)
        self._session.add(row)
        self._flush()
        return _to_loan(row)

    def update(self, loan_id: int, values: LoanValues, *, now: datetime) -> Loan:
        row = self._session.get_one(LoanModel, loan_id)
        _apply(row, values)
        row.updated_at = now
        self._flush()
        return _to_loan(row)

    def archive(self, loan_id: int, *, now: datetime) -> Loan:
        row = self._session.get_one(LoanModel, loan_id)
        row.is_archived = True
        row.updated_at = now
        self._session.flush()
        return _to_loan(row)

    def delete(self, loan_id: int) -> None:
        self._session.delete(self._session.get_one(LoanModel, loan_id))
        self._session.flush()

    def move_category(self, source_id: int, target_id: int, *, now: datetime) -> None:
        self._session.execute(
            update(LoanModel)
            .where(LoanModel.category_id == source_id)
            .values(category_id=target_id, updated_at=now)
        )
        self._flush()

    def category_in_use(self, category_id: int) -> bool:
        query = select(LoanModel.id).where(LoanModel.category_id == category_id)
        return self._session.scalar(query.limit(1)) is not None

    def account_in_use(self, account_id: int) -> bool:
        query = select(LoanModel.id).where(LoanModel.account_id == account_id)
        return self._session.scalar(query.limit(1)) is not None

    def _flush(self) -> None:
        try:
            self._session.flush()
        except IntegrityError as exc:
            # Lost a race against a concurrent loan on the same category.
            raise ConflictError("Another active loan already uses this category") from exc


class SqlAlchemyLoanLedger:
    def __init__(self, session: Session) -> None:
        self._session = session

    def has_expense(self, category_id: int, start: date, end: date) -> bool:
        query = select(TransactionModel.id).where(
            TransactionModel.category_id == category_id,
            TransactionModel.kind == TransactionKind.EXPENSE.value,
            TransactionModel.occurred_on >= start,
            TransactionModel.occurred_on <= end,
        )
        return self._session.scalar(query.limit(1)) is not None

    def income_between(self, user_id: int, start: date, end: date) -> int:
        query = (
            select(func.coalesce(func.sum(TransactionEntryModel.amount_base), 0))
            .join(TransactionModel, TransactionEntryModel.transaction_id == TransactionModel.id)
            .where(
                TransactionModel.user_id == user_id,
                TransactionModel.kind == TransactionKind.INCOME.value,
                TransactionModel.occurred_on >= start,
                TransactionModel.occurred_on <= end,
            )
        )
        return int(self._session.scalar(query) or 0)
