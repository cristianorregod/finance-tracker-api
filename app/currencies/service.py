"""Exchange rate use cases: manual rates, lookups, conversion and the official TRM sync."""

from dataclasses import dataclass
from datetime import date, timedelta

from app.core.clock import Clock
from app.core.errors import DomainValidationError
from app.currencies.domain import (
    RATE_QUOTE_CURRENCY,
    USD,
    Currency,
    ExchangeRate,
    ExchangeRateMissingError,
    ExchangeRateRepository,
    Money,
    RateSource,
    TrmQuote,
    TrmSource,
    get_currency,
    parse_rate,
)

# The TRM (Tasa Representativa del Mercado) is the official COP per USD rate.
TRM_CURRENCY = USD


def _foreign_currency(code: str) -> Currency:
    currency = get_currency(code)
    if currency == RATE_QUOTE_CURRENCY:
        raise DomainValidationError(
            f"Exchange rates are quoted in {RATE_QUOTE_CURRENCY.code}; "
            f"{RATE_QUOTE_CURRENCY.code} itself has no rate"
        )
    return currency


def _validate_range(start: date | None, end: date | None) -> None:
    if start is not None and end is not None and start > end:
        raise DomainValidationError("'from' must be on or before 'to'")


class ExchangeRateService:
    def __init__(self, *, rates: ExchangeRateRepository, clock: Clock) -> None:
        self._rates = rates
        self._clock = clock

    def list_rates(
        self, *, currency: str | None = None, start: date | None = None, end: date | None = None
    ) -> list[ExchangeRate]:
        _validate_range(start, end)
        code = _foreign_currency(currency).code if currency is not None else None
        return self._rates.list(currency=code, start=start, end=end)

    def set_manual_rate(self, currency: str, rate_date: date, rate: str) -> ExchangeRate:
        """Create or replace the rate for a day. Manual rates win over the TRM sync."""
        exchange_rate = ExchangeRate(
            currency=_foreign_currency(currency).code,
            rate_date=rate_date,
            rate=parse_rate(rate),
            source=RateSource.MANUAL,
        )
        self._rates.save(exchange_rate, now=self._clock.now())
        return exchange_rate

    def find_rate(self, currency: str, on: date) -> ExchangeRate | None:
        """The rate for ``on`` or, if there is none, the most recent previous one."""
        return self._rates.find_on_or_before(_foreign_currency(currency).code, on)

    def last_day_applied(self, currency: str, rate_date: date) -> date | None:
        """Last day whose lookup resolves to the rate of ``rate_date``: the day before the next
        rate, or None when no later rate exists."""
        following = self._rates.find_after(_foreign_currency(currency).code, rate_date)
        return following.rate_date - timedelta(days=1) if following is not None else None

    def convert(self, money: Money, target: Currency, on: date) -> Money:
        """Convert ``money`` to ``target`` with the rate valid on ``on``.

        Raises ExchangeRateMissingError when no rate exists on or before that date.
        """
        if money.currency == target:
            return money
        if money.amount == 0:
            return Money(0, target)
        if target != RATE_QUOTE_CURRENCY:
            raise DomainValidationError(
                f"Only conversions to {RATE_QUOTE_CURRENCY.code} are supported"
            )
        rate = self.find_rate(money.currency.code, on)
        if rate is None:
            code = money.currency.code
            raise ExchangeRateMissingError(
                f"No {code} exchange rate on or before {on.isoformat()}. "
                f"Register one with PUT /v1/exchange-rates/{code}/{on.isoformat()}"
            )
        return money.convert(rate.rate, target)


@dataclass(frozen=True, slots=True)
class TrmSyncResult:
    inserted: int
    updated: int
    unchanged: int
    kept_manual: int


def _daily_rates(quotes: list[TrmQuote], start: date, end: date) -> dict[date, TrmQuote]:
    """Expand each quote to every day of its validity inside ``start``..``end``.

    The TRM published for a Friday, for instance, also applies to the weekend.
    """
    daily: dict[date, TrmQuote] = {}
    for quote in sorted(quotes, key=lambda item: item.valid_from):
        day = max(quote.valid_from, start)
        last_day = min(quote.valid_to, end)
        while day <= last_day:
            daily[day] = quote
            day += timedelta(days=1)
    return daily


class TrmSyncService:
    """Idempotent import of the official TRM. Manually entered rates are never overwritten."""

    def __init__(self, *, rates: ExchangeRateRepository, source: TrmSource, clock: Clock) -> None:
        self._rates = rates
        self._source = source
        self._clock = clock

    def sync(self, start: date, end: date) -> TrmSyncResult:
        _validate_range(start, end)
        daily = _daily_rates(self._source.fetch(start, end), start, end)
        existing = {
            rate.rate_date: rate
            for rate in self._rates.list(currency=TRM_CURRENCY.code, start=start, end=end)
        }
        now = self._clock.now()
        inserted = updated = unchanged = kept_manual = 0

        for day, quote in sorted(daily.items()):
            current = existing.get(day)
            if current is not None and current.source is RateSource.MANUAL:
                kept_manual += 1
                continue
            if current is not None and current.rate == quote.rate:
                unchanged += 1
                continue
            self._rates.save(
                ExchangeRate(
                    currency=TRM_CURRENCY.code,
                    rate_date=day,
                    rate=quote.rate,
                    source=RateSource.TRM,
                ),
                now=now,
            )
            if current is None:
                inserted += 1
            else:
                updated += 1

        return TrmSyncResult(
            inserted=inserted, updated=updated, unchanged=unchanged, kept_manual=kept_manual
        )
