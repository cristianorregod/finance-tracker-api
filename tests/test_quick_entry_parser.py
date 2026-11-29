from datetime import UTC, datetime
from typing import Any

import pytest

from app.accounts.domain import Account, AccountType
from app.categories.domain import Category, CategoryKind
from app.currencies.domain import COP, USD, Currency, Money
from app.quick_entries.parser import (
    AccountMatch,
    CategoryMatch,
    category_for_text,
    description_from,
    find_account,
    find_amount_text,
    is_amount_word,
    parse_amount,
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
