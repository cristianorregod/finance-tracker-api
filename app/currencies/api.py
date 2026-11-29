"""HTTP adapter for exchange rates."""

import datetime as dt
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query
from pydantic import BaseModel, Field

from app.core.db import SessionDep
from app.currencies.domain import ExchangeRate, RateSource, format_rate
from app.currencies.infrastructure import SqlAlchemyExchangeRateRepository
from app.currencies.service import ExchangeRateService
from app.identity.api import AdminPrincipal, ClockDep, CurrentPrincipal
from app.transactions.api import TransactionServiceDep

router = APIRouter(prefix="/v1/exchange-rates", tags=["exchange-rates"])


# --- Schemas -----------------------------------------------------------------------------


class ExchangeRateResponse(BaseModel):
    currency: str
    date: dt.date
    # Units of COP per one unit of `currency`, as an exact decimal string.
    rate: str
    source: RateSource

    @classmethod
    def from_domain(cls, rate: ExchangeRate) -> "ExchangeRateResponse":
        return cls(
            currency=rate.currency,
            date=rate.rate_date,
            rate=format_rate(rate.rate),
            source=rate.source,
        )


class SetExchangeRateRequest(BaseModel):
    rate: str = Field(min_length=1, max_length=40)


# --- Dependencies ------------------------------------------------------------------------


def get_exchange_rate_service(session: SessionDep, clock: ClockDep) -> ExchangeRateService:
    return ExchangeRateService(rates=SqlAlchemyExchangeRateRepository(session), clock=clock)


ExchangeRateServiceDep = Annotated[ExchangeRateService, Depends(get_exchange_rate_service)]


# --- Routes ------------------------------------------------------------------------------


@router.get("", response_model=list[ExchangeRateResponse])
def list_exchange_rates(
    _principal: CurrentPrincipal,
    rates: ExchangeRateServiceDep,
    currency: Annotated[str | None, Query(min_length=3, max_length=3)] = None,
    start: Annotated[dt.date | None, Query(alias="from")] = None,
    end: Annotated[dt.date | None, Query(alias="to")] = None,
) -> list[ExchangeRateResponse]:
    found = rates.list_rates(currency=currency, start=start, end=end)
    return [ExchangeRateResponse.from_domain(rate) for rate in found]


@router.put("/{currency}/{rate_date}", response_model=ExchangeRateResponse)
def set_exchange_rate(
    currency: Annotated[str, Path(min_length=3, max_length=3)],
    rate_date: dt.date,
    payload: SetExchangeRateRequest,
    _admin: AdminPrincipal,
    rates: ExchangeRateServiceDep,
    transactions: TransactionServiceDep,
) -> ExchangeRateResponse:
    # Rates are shared by every user, so only administrators may change them.
    rate = rates.set_manual_rate(currency, rate_date, payload.rate)
    # Movements valued with this day's rate get their base amounts recomputed right away.
    transactions.recalculate_base_amounts(
        rate.currency, rate.rate_date, rates.last_day_applied(rate.currency, rate.rate_date)
    )
    return ExchangeRateResponse.from_domain(rate)
