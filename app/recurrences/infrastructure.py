"""SQLAlchemy persistence for recurrences and their resolved occurrences, plus the query for
match candidates."""

from collections.abc import Sequence
from datetime import date, datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    Date,
    ForeignKey,
    String,
    UniqueConstraint,
    and_,
    delete,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, aliased, mapped_column

from app.core.db import Base, UTCDateTime
from app.core.errors import ConflictError
from app.recurrences.domain import (
    Frequency,
    MatchCandidate,
    Occurrence,
    OccurrenceStatus,
    Recurrence,
    RecurrenceKind,
    RecurrenceValues,
    Schedule,
)
from app.transactions.domain import TransactionKind
from app.transactions.infrastructure import TransactionEntryModel, TransactionModel

_KIND_VALUES = ", ".join(f"'{kind.value}'" for kind in RecurrenceKind)
_FREQUENCY_VALUES = ", ".join(f"'{frequency.value}'" for frequency in Frequency)
_STATUS_VALUES = ", ".join(f"'{status.value}'" for status in OccurrenceStatus)


class RecurrenceModel(Base):
    __tablename__ = "recurrences"
    __table_args__ = (
        CheckConstraint(f"kind IN ({_KIND_VALUES})", name="kind"),
        CheckConstraint(f"frequency IN ({_FREQUENCY_VALUES})", name="frequency"),
        CheckConstraint("amount > 0", name="amount_positive"),
        # Transfers have a target account and no category; income and expenses the opposite.
        CheckConstraint(
            "(kind = 'transfer') = (to_account_id IS NOT NULL)", name="transfer_target"
        ),
        CheckConstraint("(kind = 'transfer') = (category_id IS NULL)", name="category"),
        CheckConstraint("ends_on IS NULL OR anchor_on <= ends_on", name="dates"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(60))
    kind: Mapped[str] = mapped_column(String(16))
    # Minor units of the account currency.
    amount: Mapped[int] = mapped_column(BigInteger())
    is_estimate: Mapped[bool] = mapped_column(default=False)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), index=True
    )
    to_account_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), index=True
    )
    category_id: Mapped[int | None] = mapped_column(
        ForeignKey("categories.id", ondelete="RESTRICT"), index=True
    )
    description: Mapped[str | None] = mapped_column(String(120))
    payee: Mapped[str | None] = mapped_column(String(120))
    frequency: Mapped[str] = mapped_column(String(16))
    anchor_on: Mapped[date] = mapped_column(Date())
    ends_on: Mapped[date | None] = mapped_column(Date())
    # JSON list of one or two days, e.g. [15, 31].
    days_of_month: Mapped[list[int]] = mapped_column(
        JSON(), default=list, server_default=text("'[]'")
    )
    # Deleting the loan keeps the template.
    loan_id: Mapped[int | None] = mapped_column(
        ForeignKey("loans.id", ondelete="SET NULL"), unique=True
    )
    is_active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


class RecurrenceOccurrenceModel(Base):
    __tablename__ = "recurrence_occurrences"
    __table_args__ = (
        UniqueConstraint(
            "recurrence_id", "due_on", name="uq_recurrence_occurrences_recurrence_id_due_on"
        ),
        CheckConstraint(f"status IN ({_STATUS_VALUES})", name="status"),
        # Confirmed occurrences point at their movement; skipped ones have none.
        CheckConstraint(
            "(status = 'confirmed') = (transaction_id IS NOT NULL)", name="transaction"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    recurrence_id: Mapped[int] = mapped_column(ForeignKey("recurrences.id", ondelete="CASCADE"))
    due_on: Mapped[date] = mapped_column(Date())
    status: Mapped[str] = mapped_column(String(16))
    # Deleting the movement deletes the occurrence, which becomes pending again.
    transaction_id: Mapped[int | None] = mapped_column(
        ForeignKey("transactions.id", ondelete="CASCADE"), unique=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


def _to_recurrence(row: RecurrenceModel) -> Recurrence:
    return Recurrence(
        id=row.id,
        user_id=row.user_id,
        values=RecurrenceValues(
            name=row.name,
            kind=RecurrenceKind(row.kind),
            amount=row.amount,
            is_estimate=row.is_estimate,
            account_id=row.account_id,
            to_account_id=row.to_account_id,
            category_id=row.category_id,
            description=row.description,
            payee=row.payee,
            schedule=Schedule(
                frequency=Frequency(row.frequency),
                anchor_on=row.anchor_on,
                ends_on=row.ends_on,
                days_of_month=tuple(row.days_of_month or ()),
            ),
            loan_id=row.loan_id,
            is_active=row.is_active,
        ),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _apply(row: RecurrenceModel, values: RecurrenceValues) -> None:
    row.name = values.name
    row.kind = values.kind.value
    row.amount = values.amount
    row.is_estimate = values.is_estimate
    row.account_id = values.account_id
    row.to_account_id = values.to_account_id
    row.category_id = values.category_id
    row.description = values.description
    row.payee = values.payee
    row.frequency = values.schedule.frequency.value
    row.anchor_on = values.schedule.anchor_on
    row.ends_on = values.schedule.ends_on
    row.days_of_month = list(values.schedule.days_of_month)
    row.loan_id = values.loan_id
    row.is_active = values.is_active


def _to_occurrence(row: RecurrenceOccurrenceModel) -> Occurrence:
    return Occurrence(
        recurrence_id=row.recurrence_id,
        due_on=row.due_on,
        status=OccurrenceStatus(row.status),
        transaction_id=row.transaction_id,
    )


class SqlAlchemyRecurrenceRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get(self, user_id: int, recurrence_id: int) -> Recurrence | None:
        row = self._session.scalar(
            select(RecurrenceModel).where(
                RecurrenceModel.id == recurrence_id, RecurrenceModel.user_id == user_id
            )
        )
        return _to_recurrence(row) if row is not None else None

    def list(self, user_id: int, *, active_only: bool) -> list[Recurrence]:
        query = select(RecurrenceModel).where(RecurrenceModel.user_id == user_id)
        if active_only:
            query = query.where(RecurrenceModel.is_active.is_(True))
        query = query.order_by(RecurrenceModel.name, RecurrenceModel.id)
        return [_to_recurrence(row) for row in self._session.scalars(query)]

    def for_loan(self, loan_id: int) -> Recurrence | None:
        row = self._session.scalar(
            select(RecurrenceModel).where(RecurrenceModel.loan_id == loan_id)
        )
        return _to_recurrence(row) if row is not None else None

    def ids_by_loan(self, user_id: int) -> dict[int, int]:
        query = select(RecurrenceModel.loan_id, RecurrenceModel.id).where(
            RecurrenceModel.user_id == user_id, RecurrenceModel.loan_id.is_not(None)
        )
        return {loan_id: recurrence_id for loan_id, recurrence_id in self._session.execute(query)}

    def add(self, user_id: int, values: RecurrenceValues, *, now: datetime) -> Recurrence:
        row = RecurrenceModel(user_id=user_id, created_at=now, updated_at=now)
        _apply(row, values)
        self._session.add(row)
        self._flush()
        return _to_recurrence(row)

    def update(self, recurrence_id: int, values: RecurrenceValues, *, now: datetime) -> Recurrence:
        row = self._session.get_one(RecurrenceModel, recurrence_id)
        _apply(row, values)
        row.updated_at = now
        self._flush()
        return _to_recurrence(row)

    def delete(self, recurrence_id: int) -> None:
        # Occurrences go with the template (database cascade); transactions stay.
        self._session.execute(delete(RecurrenceModel).where(RecurrenceModel.id == recurrence_id))

    def move_category(self, source_id: int, target_id: int, *, now: datetime) -> None:
        self._session.execute(
            update(RecurrenceModel)
            .where(RecurrenceModel.category_id == source_id)
            .values(category_id=target_id, updated_at=now)
        )

    def category_in_use(self, category_id: int) -> bool:
        query = select(RecurrenceModel.id).where(RecurrenceModel.category_id == category_id)
        return self._session.scalar(query.limit(1)) is not None

    def account_in_use(self, account_id: int) -> bool:
        query = select(RecurrenceModel.id).where(
            or_(
                RecurrenceModel.account_id == account_id,
                RecurrenceModel.to_account_id == account_id,
            )
        )
        return self._session.scalar(query.limit(1)) is not None

    def _flush(self) -> None:
        try:
            self._session.flush()
        except IntegrityError as exc:
            # Lost a race against a concurrent template for the same loan.
            raise ConflictError("This loan already has a recurrence") from exc


class SqlAlchemyOccurrenceRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get(self, recurrence_id: int, due_on: date) -> Occurrence | None:
        row = self._session.scalar(
            select(RecurrenceOccurrenceModel).where(
                RecurrenceOccurrenceModel.recurrence_id == recurrence_id,
                RecurrenceOccurrenceModel.due_on == due_on,
            )
        )
        return _to_occurrence(row) if row is not None else None

    def between(self, recurrence_ids: Sequence[int], start: date, end: date) -> list[Occurrence]:
        if not recurrence_ids:
            return []
        query = select(RecurrenceOccurrenceModel).where(
            RecurrenceOccurrenceModel.recurrence_id.in_(recurrence_ids),
            RecurrenceOccurrenceModel.due_on >= start,
            RecurrenceOccurrenceModel.due_on <= end,
        )
        return [_to_occurrence(row) for row in self._session.scalars(query)]

    def add(self, user_id: int, occurrence: Occurrence, *, now: datetime) -> Occurrence:
        row = RecurrenceOccurrenceModel(
            user_id=user_id,
            recurrence_id=occurrence.recurrence_id,
            due_on=occurrence.due_on,
            status=occurrence.status.value,
            transaction_id=occurrence.transaction_id,
            created_at=now,
            updated_at=now,
        )
        self._session.add(row)
        try:
            self._session.flush()
        except IntegrityError as exc:
            # A concurrent request resolved the same occurrence or linked the same movement.
            raise ConflictError("This occurrence was just resolved") from exc
        return _to_occurrence(row)

    def delete(self, recurrence_id: int, due_on: date) -> None:
        self._session.execute(
            delete(RecurrenceOccurrenceModel).where(
                RecurrenceOccurrenceModel.recurrence_id == recurrence_id,
                RecurrenceOccurrenceModel.due_on == due_on,
            )
        )

    def is_linked(self, transaction_id: int) -> bool:
        query = select(RecurrenceOccurrenceModel.id).where(
            RecurrenceOccurrenceModel.transaction_id == transaction_id
        )
        return self._session.scalar(query.limit(1)) is not None


_MATCHABLE = (
    TransactionKind.INCOME.value,
    TransactionKind.EXPENSE.value,
    TransactionKind.TRANSFER.value,
)


class SqlAlchemyMatchCandidateReader:
    def __init__(self, session: Session) -> None:
        self._session = session

    def unlinked_between(self, user_id: int, start: date, end: date) -> list[MatchCandidate]:
        # The source entry: the only one of income and expenses, the outgoing one of a
        # transfer. The target entry exists for transfers only.
        source = aliased(TransactionEntryModel)
        target = aliased(TransactionEntryModel)
        query = (
            select(
                TransactionModel.id,
                TransactionModel.kind,
                TransactionModel.occurred_on,
                source.account_id,
                target.account_id,
                TransactionModel.category_id,
                source.amount,
                TransactionModel.description,
            )
            .join(source, source.transaction_id == TransactionModel.id)
            .outerjoin(
                target,
                and_(
                    target.transaction_id == TransactionModel.id,
                    target.id != source.id,
                    target.amount > 0,
                ),
            )
            .outerjoin(
                RecurrenceOccurrenceModel,
                RecurrenceOccurrenceModel.transaction_id == TransactionModel.id,
            )
            .where(
                TransactionModel.user_id == user_id,
                TransactionModel.kind.in_(_MATCHABLE),
                TransactionModel.occurred_on >= start,
                TransactionModel.occurred_on <= end,
                RecurrenceOccurrenceModel.id.is_(None),
                or_(
                    TransactionModel.kind != TransactionKind.TRANSFER.value,
                    source.amount < 0,
                ),
            )
            .order_by(TransactionModel.occurred_on, TransactionModel.id)
        )
        return [
            MatchCandidate(
                transaction_id=transaction_id,
                kind=kind,
                occurred_on=occurred_on,
                account_id=account_id,
                to_account_id=to_account_id,
                category_id=category_id,
                amount=abs(amount),
                description=description,
            )
            for (
                transaction_id,
                kind,
                occurred_on,
                account_id,
                to_account_id,
                category_id,
                amount,
                description,
            ) in self._session.execute(query)
        ]
