from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from app.accounts.domain import Account, AccountType
from app.categories.domain import Category, CategoryKind
from app.currencies.domain import COP, USD, Currency, Money
from app.quick_entries.domain import spoken_amount
from app.quick_entries.parser import (
    AccountMatch,
    CategoryMatch,
    TransferStrength,
    category_for_text,
    description_from,
    find_account,
    find_amount_text,
    find_amounts,
    find_transfer_accounts,
    find_transfer_words,
    is_amount_word,
    mentions_dollars,
    parse_amount,
    round_to_input,
    selectable_categories,
)

NOW = datetime(2026, 1, 15, tzinfo=UTC)


def _account(account_id: int, name: str, **fields: Any) -> Account:
    values: dict[str, Any] = {
        "id": account_id,
        "user_id": 1,
        "name": name,
        "type": AccountType.CHECKING,
        "currency": "COP",
        "institution": None,
        "icon": None,
        "color": None,
        "include_in_net_worth": True,
        "is_archived": False,
        "sort_order": 0,
        "credit_limit": None,
        "statement_day": None,
        "payment_due_day": None,
        "created_at": NOW,
        "updated_at": NOW,
        **fields,
    }
    return Account(**values)


def _category(
    category_id: int,
    name: str,
    kind: CategoryKind = CategoryKind.EXPENSE,
    parent_id: int | None = None,
    *,
    archived: bool = False,
) -> Category:
    return Category(
        id=category_id,
        user_id=1,
        parent_id=parent_id,
        name=name,
        kind=kind,
        icon=None,
        color=None,
        sort_order=0,
        is_archived=archived,
        created_at=NOW,
        updated_at=NOW,
    )


ACCOUNTS = [
    _account(1, "Banco A"),
    _account(2, "Efectivo", type=AccountType.CASH),
    _account(3, "Billetera USD", type=AccountType.DIGITAL_WALLET, currency="USD"),
    _account(4, "Tarjeta Visa", type=AccountType.CREDIT_CARD, aliases=("bdb", "debito 1234")),
    _account(5, "Tarjeta Master", type=AccountType.CREDIT_CARD),
    _account(6, "Ahorros", type=AccountType.SAVINGS),
]

INCOME = CategoryKind.INCOME
CATEGORIES = [
    _category(10, "Ingresos", INCOME),
    _category(11, "Salario", INCOME, 10),
    _category(12, "Honorarios", INCOME, 10),
    _category(30, "Alimentación"),
    _category(31, "Mercado", parent_id=30),
    _category(32, "Restaurantes", parent_id=30),
    _category(40, "Transporte"),
    _category(41, "Taxi y transporte público", parent_id=40),
    _category(70, "Créditos"),
    _category(71, "Vehículo", parent_id=70),
    _category(72, "Libre inversión", parent_id=70, archived=True),
    _category(80, "Impuestos"),
    _category(90, "Otros gastos"),
    _category(95, "Viejo grupo", archived=True),
]
OPTIONS = selectable_categories(CATEGORIES, (CategoryKind.EXPENSE, CategoryKind.INCOME))


@pytest.mark.parametrize(
    ("text", "currency", "expected"),
    [
        ("45k", COP, "45000"),
        ("45K", COP, "45000"),
        ("12 mil", COP, "12000"),
        ("1.250.000", COP, "1250000"),
        ("2,5 millones", COP, "2500000"),
        ("1 millón", COP, "1000000"),
        ("3m", COP, "3000000"),
        ("$ 80.000", COP, "80000"),
        ("$45.000,00", COP, "45000"),
        ("45.000.", COP, "45000"),
        # COP rounds to whole pesos, USD to cents.
        ("12.5", COP, "13"),
        ("12,99", USD, "12.99"),
        ("US$ 12,99", USD, "12.99"),
        ("1,5k", USD, "1500"),
    ],
)
def test_amounts_follow_the_app_formats(text: str, currency: Currency, expected: str) -> None:
    money = parse_amount(text, currency)

    assert money is not None
    assert money.to_decimal_string() == expected


@pytest.mark.parametrize("text", ["", "abc", "0", "-45000", "1.2.3", "1" * 19])
def test_non_amounts_are_rejected(text: str) -> None:
    assert parse_amount(text, COP) is None


def test_wallet_amounts_accept_comma_grouping_and_currency_codes() -> None:
    assert parse_amount("45,000.00", COP, allow_comma_grouping=True) == Money(4_500_000, COP)
    assert parse_amount("COP 45.000,00", COP, allow_comma_grouping=True) == Money(4_500_000, COP)
    assert parse_amount("USD 9.99", USD, allow_comma_grouping=True) == Money(999, USD)
    # Without the flag a comma is a decimal mark, as in the app.
    assert parse_amount("45,000", COP) == Money(4_500, COP)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("45k almuerzo visa", "45k"),
        ("Café 12 mil", "12k"),
        ("2,5 millones nómina", "2,5m"),
        ("pagué $ 80.000 de mercado", "80.000"),
        ("cena 45.000.", "45.000"),
        ("sin monto", None),
    ],
)
def test_the_first_number_is_the_amount(text: str, expected: str | None) -> None:
    assert find_amount_text(text) == expected


def test_every_amount_is_found_in_order() -> None:
    found = find_amounts("transferí 2 millones a inversión, recibí 480 dólares")

    assert [(amount.text, amount.currency) for amount in found] == [("2m", None), ("480", "USD")]
    assert find_amounts("sin monto") == []


@pytest.mark.parametrize(
    ("text", "currency"),
    [
        ("100 dólares de nómina", "USD"),
        ("12,99 usd", "USD"),
        ("US$12,99", "USD"),
        ("USD 9.99", "USD"),
        ("45 mil pesos almuerzo", "COP"),
        ("2 millones de pesos", "COP"),
        ("COP 45.000,00", "COP"),
        ("45,000.00 COP", "COP"),
        # A bare "$" or a following word that is not a currency tags nothing.
        ("$ 80.000", None),
        ("20 mil de nómina", None),
        ("45k almuerzo", None),
    ],
)
def test_amounts_carry_the_currency_written_next_to_them(text: str, currency: str | None) -> None:
    assert find_amounts(text)[0].currency == currency


def test_converted_amounts_round_half_up_to_whole_pesos_or_cents() -> None:
    assert round_to_input(Decimal("50600.5"), COP) == Money(5_060_100, COP)
    assert round_to_input(Decimal("50600.49"), COP) == Money(5_060_000, COP)
    assert round_to_input(Decimal("487.745"), USD) == Money(48_775, USD)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("12 dólares", True),
        ("12 DOLARES almuerzo", True),
        ("1 dólar", True),
        ("12 usd", True),
        ("12usd", True),
        ("US$ 12,99", True),
        ("$ 12.000", False),
        ("12 pesos", False),
        ("carro usado", False),
    ],
)
def test_dollar_words_are_recognized(text: str, expected: bool) -> None:
    assert mentions_dollars(text) is expected


@pytest.mark.parametrize(
    ("money", "expected"),
    [
        (Money(4_500_000, COP), "45.000 pesos"),
        (Money(250_000_000, COP), "2.500.000 pesos"),
        (Money(100, COP), "1 peso"),
        (Money(1_299, USD), "12,99 dólares"),
        (Money(48_000, USD), "480,00 dólares"),
        (Money(100, USD), "1,00 dólar"),
        (Money(123_456, Currency("EUR", 2)), "1.234,56 EUR"),
    ],
)
def test_spoken_amounts_name_the_currency(money: Money, expected: str) -> None:
    assert spoken_amount(money) == expected


def test_amount_words_are_recognized() -> None:
    assert [is_amount_word(word) for word in ["45k", "mil", "$80.000", "12,99,", "visa"]] == [
        True,
        True,
        True,
        True,
        False,
    ]


@pytest.mark.parametrize(
    ("tokens", "account_id", "match", "used"),
    [
        (["45k", "almuerzo", "bdb"], 4, AccountMatch.ALIAS, {2}),
        (["30k", "debito-1234"], 4, AccountMatch.ALIAS, {1}),
        (["20k", "debito", "1234."], 4, AccountMatch.ALIAS, {1, 2}),
        (["45k", "mercado", "banco", "a"], 1, AccountMatch.NAME, {2, 3}),
        (["45k", "almuerzo", "tarjeta", "visa"], 4, AccountMatch.NAME, {2, 3}),
        (["45k", "almuerzo", "visa."], 4, AccountMatch.ALIAS, {2}),
        (["10k", "MC"], 5, AccountMatch.ALIAS, {1}),
        (["10k", "cash"], 2, AccountMatch.ALIAS, {1}),
        (["10k", "ahorro"], 6, AccountMatch.ALIAS, {1}),
        (["10k", "billetera"], 3, AccountMatch.NAME, {1}),
    ],
)
def test_accounts_are_found_by_alias_then_name(
    tokens: list[str], account_id: int, match: AccountMatch, used: set[int]
) -> None:
    found = find_account(tokens, ACCOUNTS)

    assert found is not None
    assert (found.account.id, found.match, set(found.tokens)) == (account_id, match, used)


@pytest.mark.parametrize(
    "tokens",
    [
        ["45k", "almuerzo"],
        # Generic or ambiguous words name no account.
        ["10k", "tarjeta"],
        ["10k", "banco"],
        ["10k", "nomina"],
    ],
)
def test_unknown_or_ambiguous_accounts_are_not_found(tokens: list[str]) -> None:
    assert find_account(tokens, ACCOUNTS) is None


def test_an_alias_shared_by_two_accounts_is_ambiguous() -> None:
    accounts = [_account(1, "Uno", aliases=("bdb",)), _account(2, "Dos", aliases=("bdb",))]

    assert find_account(["5k", "bdb"], accounts) is None


def test_the_longest_alias_wins() -> None:
    accounts = [
        _account(1, "Uno", aliases=("visa",)),
        _account(2, "Dos", aliases=("visa banco a",)),
    ]

    found = find_account(["Visa", "Banco", "A"], accounts)
    assert found is not None
    assert found.account.id == 2


@pytest.mark.parametrize(
    ("tokens", "strength", "used"),
    [
        (["transferí", "20k"], TransferStrength.STRONG, {0}),
        (["20k", "Transferencia"], TransferStrength.STRONG, {1}),
        (["transfiero", "20k"], TransferStrength.STRONG, {0}),
        (["trasladé", "20k"], TransferStrength.STRONG, {0}),
        (["pasé", "20k"], TransferStrength.WEAK, {0}),
        (["movi", "20k"], TransferStrength.WEAK, {0}),
        (["envié", "20k"], TransferStrength.WEAK, {0}),
        (["pasé", "la", "transferencia"], TransferStrength.STRONG, {0, 2}),
    ],
)
def test_transfer_words_are_strong_or_weak(
    tokens: list[str], strength: TransferStrength, used: set[int]
) -> None:
    found = find_transfer_words(tokens)

    assert found is not None
    assert (found.strength, set(found.tokens)) == (strength, used)


@pytest.mark.parametrize("tokens", [["45k", "almuerzo"], ["45k", "pasaje"], ["me", "pasaron"]])
def test_other_words_are_not_transfer_words(tokens: list[str]) -> None:
    assert find_transfer_words(tokens) is None


@pytest.mark.parametrize(
    ("tokens", "source", "destination"),
    [
        (["20k", "de", "banco", "a", "a", "ahorros"], 1, 6),
        (["20k", "a", "ahorros", "desde", "banco", "a"], 1, 6),
        (["20k", "hacia", "ahorros", "del", "efectivo"], 2, 6),
        # Without markers, the first account mentioned is the source.
        (["20k", "efectivo", "ahorros"], 2, 6),
        # Only one marker: it decides both ends.
        (["20k", "a", "billetera", "bdb"], 4, 3),
        (["20k", "billetera", "desde", "bdb"], 4, 3),
        # "cuenta de" is part of how an account is called, not a "from" marker.
        (["20k", "del", "efectivo", "a", "mi", "cuenta", "de", "ahorros"], 2, 6),
    ],
)
def test_transfers_find_the_source_and_the_destination(
    tokens: list[str], source: int, destination: int
) -> None:
    found = find_transfer_accounts(tokens, ACCOUNTS)

    assert found is not None
    assert (found.source.account.id, found.destination.account.id) == (source, destination)


def test_two_accounts_with_names_of_the_same_length_are_both_found() -> None:
    accounts = [_account(1, "Banco A"), _account(2, "Banco B")]

    found = find_transfer_accounts(["de", "banco", "b", "a", "banco", "a"], accounts)

    assert found is not None
    assert (found.source.account.id, found.destination.account.id) == (2, 1)
    assert set(found.markers) == {0, 3}


@pytest.mark.parametrize(
    "tokens",
    [
        ["20k", "a", "ahorros"],
        # The same account twice is not a transfer.
        ["20k", "de", "bdb", "a", "visa"],
    ],
)
def test_transfers_need_two_different_accounts(tokens: list[str]) -> None:
    assert find_transfer_accounts(tokens, ACCOUNTS) is None


def test_selectable_categories_follow_the_app_rule() -> None:
    names = [category.name for category in OPTIONS]

    assert names == [
        "Mercado",
        "Restaurantes",
        "Taxi y transporte público",
        "Vehículo",
        "Impuestos",
        "Otros gastos",
        "Salario",
        "Honorarios",
    ]


@pytest.mark.parametrize(
    ("text", "name", "match"),
    [
        ("almuerzo", "Restaurantes", CategoryMatch.KEYWORD),
        ("Café con pan", "Restaurantes", CategoryMatch.KEYWORD),
        ("supermercado", "Mercado", CategoryMatch.KEYWORD),
        ("uber al aeropuerto", "Taxi y transporte público", CategoryMatch.KEYWORD),
        ("sueldo", "Salario", CategoryMatch.KEYWORD),
        ("nómina", "Salario", CategoryMatch.KEYWORD),
        ("cuota vehículo", "Vehículo", CategoryMatch.NAME),
        ("honorarios proyecto", "Honorarios", CategoryMatch.NAME),
        ("impuestos", "Impuestos", CategoryMatch.NAME),
    ],
)
def test_categories_by_keyword_then_by_name(text: str, name: str, match: CategoryMatch) -> None:
    found = category_for_text(text, OPTIONS)

    assert found is not None
    assert (found[0].name, found[1]) == (name, match)


def test_keywords_need_the_category_to_exist() -> None:
    # "gimnasio" maps to "Gimnasio", which this user does not have.
    assert category_for_text("gimnasio", OPTIONS) is None
    assert category_for_text("libre inversión", OPTIONS) is None


@pytest.mark.parametrize(
    ("tokens", "expected"),
    [
        (["almuerzo", "con", "la"], "Almuerzo"),
        (["cena", "en", "el", "restaurante."], "Cena en el restaurante"),
        (["pesos", "de", "mercado", "con", "tarjeta"], "Mercado"),
        (["con", "la"], ""),
        (["-", "café"], "Café"),
    ],
)
def test_descriptions_drop_filler_words_at_the_edges(tokens: list[str], expected: str) -> None:
    assert description_from(tokens) == expected
