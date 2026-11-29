from decimal import Decimal

import pytest

from app.core.errors import DomainValidationError
from app.currencies.domain import (
    COP,
    USD,
    Currency,
    Money,
    format_rate,
    get_currency,
    parse_rate,
)


def test_registry_resolves_codes_case_insensitively() -> None:
    assert get_currency("cop") is COP
    assert get_currency(" USD ") is USD
    assert COP.exponent == USD.exponent == 2


def test_registry_rejects_unsupported_currencies() -> None:
    with pytest.raises(DomainValidationError, match="Unsupported currency 'EUR'"):
        get_currency("EUR")


@pytest.mark.parametrize(
    ("text", "currency", "minor_units"),
    [
        ("45000", COP, 4_500_000),
        ("12.50", USD, 1250),
        ("12.5", USD, 1250),
        ("12.500", USD, 1250),
        ("-3.25", USD, -325),
        ("0.01", USD, 1),
        ("0", COP, 0),
        (" 7 ", COP, 700),
    ],
)
def test_parse_decimal_strings_to_minor_units(
    text: str, currency: Currency, minor_units: int
) -> None:
    money = Money.parse(text, currency)

    assert money == Money(minor_units, currency)


@pytest.mark.parametrize(
    "text", ["", "abc", "1e5", "12,50", "+5", "1.", ".5", "1 000", "NaN", "Infinity"]
)
def test_parse_rejects_malformed_amounts(text: str) -> None:
    with pytest.raises(DomainValidationError, match="decimal string"):
        Money.parse(text, USD)


def test_parse_rejects_more_decimals_than_the_currency_allows() -> None:
    with pytest.raises(DomainValidationError, match="at most 2 decimal places"):
        Money.parse("12.345", USD)


def test_parse_rejects_amounts_outside_the_bigint_range() -> None:
    with pytest.raises(DomainValidationError, match="too large"):
        Money.parse("999999999999999999", COP)


@pytest.mark.parametrize(
    ("minor_units", "currency", "text"),
    [
        (4_500_000, COP, "45000"),
        (1250, USD, "12.50"),
        (1205, USD, "12.05"),
        (1200, USD, "12"),
        (-325, USD, "-3.25"),
        (1, USD, "0.01"),
        (-1, USD, "-0.01"),
        (0, COP, "0"),
    ],
)
def test_format_as_decimal_strings(minor_units: int, currency: Currency, text: str) -> None:
    assert Money(minor_units, currency).to_decimal_string() == text


def test_arithmetic_keeps_the_currency() -> None:
    a, b = Money(1000, USD), Money(250, USD)

    assert a + b == Money(1250, USD)
    assert a - b == Money(750, USD)
    assert -a == Money(-1000, USD)


def test_arithmetic_rejects_mixed_currencies() -> None:
    with pytest.raises(ValueError, match="Cannot combine USD and COP"):
        _ = Money(1, USD) + Money(1, COP)


def test_convert_multiplies_by_the_rate() -> None:
    assert Money(100_000, USD).convert(Decimal("4100.25"), COP) == Money(410_025_000, COP)


def test_convert_rounds_half_up_to_minor_units() -> None:
    # 0.01 USD x 3498.46 = 34.9846 COP -> 34.98; 0.01 USD x 3498.50 = 34.985 -> 34.99.
    assert Money(1, USD).convert(Decimal("3498.46"), COP) == Money(3498, COP)
    assert Money(1, USD).convert(Decimal("3498.50"), COP) == Money(3499, COP)
    assert Money(-1, USD).convert(Decimal("3498.50"), COP) == Money(-3499, COP)


def test_parse_and_format_rates() -> None:
    assert parse_rate("4100.250") == Decimal("4100.25")
    assert format_rate(parse_rate("4100.250")) == "4100.25"
    assert format_rate(parse_rate("4100")) == "4100"
    assert format_rate(parse_rate("0.000250")) == "0.00025"


@pytest.mark.parametrize("text", ["0", "0.00", "-1", "abc", "1e3", "1,5"])
def test_parse_rate_rejects_non_positive_or_malformed_values(text: str) -> None:
    with pytest.raises(DomainValidationError):
        parse_rate(text)
