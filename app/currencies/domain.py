"""Monetary vocabulary shared by the ledger: currencies, money, exchange rates and their ports.

Amounts are integers in the currency's minor units (ISO 4217 exponent), never floats. The API
exchanges them as decimal strings, parsed and formatted here.
"""

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, localcontext
from enum import StrEnum
from typing import Protocol

from app.core.errors import DomainValidationError


@dataclass(frozen=True, slots=True)
class Currency:
    code: str
    # Number of minor-unit digits (ISO 4217 exponent): 2 means amounts are stored in cents.
    exponent: int


COP = Currency("COP", 2)
USD = Currency("USD", 2)
CURRENCIES: dict[str, Currency] = {currency.code: currency for currency in (COP, USD)}

DEFAULT_BASE_CURRENCY = COP
# Exchange rates are public data quoted in this currency: `rate` is how many COP one unit of
# the foreign currency is worth.
RATE_QUOTE_CURRENCY = COP

# Amounts are persisted as signed 64-bit integers.
MAX_MINOR_UNITS = 2**63 - 1

_AMOUNT_PATTERN = re.compile(r"^-?\d{1,18}(\.\d{1,18})?$")
_RATE_PATTERN = re.compile(r"^\d{1,12}(\.\d{1,10})?$")
# Enough digits for any bigint amount multiplied by any accepted rate, so no rounding happens
# before the explicit final rounding.
_CONVERSION_PRECISION = 60


def get_currency(code: str) -> Currency:
    """Resolve an ISO 4217 code (case-insensitive) to a supported currency."""
    currency = CURRENCIES.get(code.strip().upper())
    if currency is None:
        supported = ", ".join(sorted(CURRENCIES))
        raise DomainValidationError(f"Unsupported currency {code!r}; supported: {supported}")
    return currency


@dataclass(frozen=True, slots=True)
class Money:
    """An exact amount: an integer number of minor units of one currency."""

    amount: int
    currency: Currency

    @classmethod
    def parse(cls, value: str, currency: Currency) -> "Money":
        """Parse a decimal string such as ``"45000"`` or ``"-12.50"``.

        Extra decimal places are rejected rather than rounded, so amounts stay exact.
        """
        text = value.strip()
        if not _AMOUNT_PATTERN.match(text):
            raise DomainValidationError(
                f'Amount {value!r} must be a decimal string such as "45000" or "12.50"'
            )
        decimal = Decimal(text)
        exponent = decimal.normalize().as_tuple().exponent
        assert isinstance(exponent, int)  # finite by construction (regex above)
        if -exponent > currency.exponent:
            raise DomainValidationError(
                f"{currency.code} amounts allow at most {currency.exponent} decimal places"
            )
        minor_units = int(decimal.scaleb(currency.exponent))
        if abs(minor_units) > MAX_MINOR_UNITS:
            raise DomainValidationError(f"Amount {value!r} is too large")
        return cls(minor_units, currency)

    def to_decimal_string(self) -> str:
        """Format for the API: ``"45000"`` when there is no fraction, else every minor digit
        (``"12.50"``)."""
        sign = "-" if self.amount < 0 else ""
        whole, fraction = divmod(abs(self.amount), 10**self.currency.exponent)
        if fraction == 0:
            return f"{sign}{whole}"
        return f"{sign}{whole}.{fraction:0{self.currency.exponent}d}"

    def convert(self, rate: Decimal, target: Currency) -> "Money":
        """Convert with ``rate`` (units of ``target`` per unit of this currency), rounding half
        up to the target's minor units."""
        with localcontext() as context:
            context.prec = _CONVERSION_PRECISION
            scale = Decimal(10) ** (target.exponent - self.currency.exponent)
            value = Decimal(self.amount) * rate * scale
            minor_units = int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))
        return Money(minor_units, target)

    def __add__(self, other: "Money") -> "Money":
        self._require_same_currency(other)
        return Money(self.amount + other.amount, self.currency)

    def __sub__(self, other: "Money") -> "Money":
        self._require_same_currency(other)
        return Money(self.amount - other.amount, self.currency)

    def __neg__(self) -> "Money":
        return Money(-self.amount, self.currency)

    def _require_same_currency(self, other: "Money") -> None:
        if other.currency != self.currency:
            raise ValueError(
                f"Cannot combine {self.currency.code} and {other.currency.code} amounts"
            )


def parse_rate(value: str) -> Decimal:
    """Parse an exchange rate given as a positive decimal string (e.g. ``"4100.25"``)."""
    text = value.strip()
    if not _RATE_PATTERN.match(text):
        raise DomainValidationError(
            f'Exchange rate {value!r} must be a positive decimal string such as "4100.25"'
        )
    rate = Decimal(text)
    if rate <= 0:
        raise DomainValidationError("Exchange rate must be greater than zero")
    return rate


def format_rate(rate: Decimal) -> str:
    """Canonical decimal string without exponent notation or trailing zeros."""
    return format(rate.normalize(), "f")


class RateSource(StrEnum):
    MANUAL = "manual"
    TRM = "trm"


@dataclass(frozen=True, slots=True)
class ExchangeRate:
    """Units of ``RATE_QUOTE_CURRENCY`` per one unit of ``currency`` on ``rate_date``."""

    currency: str
    rate_date: date
    rate: Decimal
    source: RateSource


class ExchangeRateMissingError(DomainValidationError):
    code = "exchange_rate_missing"


@dataclass(frozen=True, slots=True)
class TrmQuote:
    """One official TRM value and the calendar days it applies to (both inclusive)."""

    valid_from: date
    valid_to: date
    rate: Decimal


class ExchangeRateSourceError(Exception):
    """The external rate source could not be reached or returned unusable data."""


class ExchangeRateRepository(Protocol):
    def get(self, currency: str, rate_date: date) -> ExchangeRate | None: ...

    def find_on_or_before(self, currency: str, rate_date: date) -> ExchangeRate | None:
        """The rate for ``rate_date`` or, if missing, the most recent previous one."""
        ...

    def find_after(self, currency: str, rate_date: date) -> ExchangeRate | None:
        """The first rate dated strictly after ``rate_date``."""
        ...

    def list(
        self, *, currency: str | None, start: date | None, end: date | None
    ) -> list[ExchangeRate]:
        """Rates matching the filters, most recent first."""
        ...

    def save(self, rate: ExchangeRate, *, now: datetime) -> None:
        """Insert the rate or replace the existing one for the same currency and date."""
        ...


class TrmSource(Protocol):
    def fetch(self, start: date, end: date) -> list[TrmQuote]:
        """Official TRM quotes whose validity overlaps ``start``..``end``.

        Raises ExchangeRateSourceError when the source fails.
        """
        ...
