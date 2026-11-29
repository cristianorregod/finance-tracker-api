"""SQLAlchemy persistence for exchange rates."""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, Date, String, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.core.db import Base, DecimalString, UTCDateTime
from app.currencies.domain import ExchangeRate, RateSource

_SOURCE_VALUES = ", ".join(f"'{source.value}'" for source in RateSource)


class ExchangeRateModel(Base):
    """Public reference data: rates do not belong to a user."""

    __tablename__ = "exchange_rates"
    __table_args__ = (CheckConstraint(f"source IN ({_SOURCE_VALUES})", name="source"),)

    currency: Mapped[str] = mapped_column(String(3), primary_key=True)
    rate_date: Mapped[date] = mapped_column(Date(), primary_key=True)
    rate: Mapped[Decimal] = mapped_column(DecimalString(32))
    source: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


def _to_exchange_rate(row: ExchangeRateModel) -> ExchangeRate:
    return ExchangeRate(
        currency=row.currency,
        rate_date=row.rate_date,
        rate=row.rate,
        source=RateSource(row.source),
    )


class SqlAlchemyExchangeRateRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get(self, currency: str, rate_date: date) -> ExchangeRate | None:
        row = self._session.get(ExchangeRateModel, (currency, rate_date))
        return _to_exchange_rate(row) if row is not None else None

    def find_on_or_before(self, currency: str, rate_date: date) -> ExchangeRate | None:
        row = self._session.scalar(
            select(ExchangeRateModel)
            .where(ExchangeRateModel.currency == currency, ExchangeRateModel.rate_date <= rate_date)
            .order_by(ExchangeRateModel.rate_date.desc())
            .limit(1)
        )
        return _to_exchange_rate(row) if row is not None else None

    def find_after(self, currency: str, rate_date: date) -> ExchangeRate | None:
        row = self._session.scalar(
            select(ExchangeRateModel)
            .where(ExchangeRateModel.currency == currency, ExchangeRateModel.rate_date > rate_date)
            .order_by(ExchangeRateModel.rate_date)
            .limit(1)
        )
        return _to_exchange_rate(row) if row is not None else None

    def list(
        self, *, currency: str | None, start: date | None, end: date | None
    ) -> list[ExchangeRate]:
        query = select(ExchangeRateModel)
        if currency is not None:
            query = query.where(ExchangeRateModel.currency == currency)
        if start is not None:
            query = query.where(ExchangeRateModel.rate_date >= start)
        if end is not None:
            query = query.where(ExchangeRateModel.rate_date <= end)
        query = query.order_by(ExchangeRateModel.rate_date.desc(), ExchangeRateModel.currency)
        return [_to_exchange_rate(row) for row in self._session.scalars(query)]

    def save(self, rate: ExchangeRate, *, now: datetime) -> None:
        row = self._session.get(ExchangeRateModel, (rate.currency, rate.rate_date))
        if row is None:
            row = ExchangeRateModel(
                currency=rate.currency, rate_date=rate.rate_date, created_at=now
            )
            self._session.add(row)
        row.rate = rate.rate
        row.source = rate.source.value
        row.updated_at = now
        self._session.flush()
