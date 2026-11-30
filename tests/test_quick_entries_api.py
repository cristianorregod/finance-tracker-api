from datetime import date, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.errors import ConflictError
from app.currencies.infrastructure import SqlAlchemyExchangeRateRepository
from app.currencies.service import ExchangeRateService
from app.quick_entries.infrastructure import SqlAlchemyIdempotencyStore
from tests.support import (
    FrozenClock,
    UserFactory,
    auth_headers,
    bearer,
    category_id,
    create_account,
    create_transaction,
)

NO_AMOUNT = "No encontré el monto. Prueba con algo como «45k almuerzo visa»."


def _key(client: TestClient, headers: dict[str, str], *scopes: str) -> dict[str, str]:
    response = client.post(
        "/v1/api-keys", json={"name": "Atajos", "scopes": list(scopes)}, headers=headers
    )
    assert response.status_code == 201, response.text
    return bearer(response.json()["key"])


def _post(
    client: TestClient,
    headers: dict[str, str],
    *,
    idempotency_key: str | None = None,
    path: str = "/v1/quick-entries",
    **body: Any,
) -> Any:
    extra = {"Idempotency-Key": idempotency_key} if idempotency_key is not None else {}
    return client.post(path, json=body, headers={**headers, **extra})


def _quick(client: TestClient, headers: dict[str, str], **body: Any) -> dict[str, Any]:
    response = _post(client, headers, **body)
    assert response.status_code == 201, response.text
    return response.json()


def _transactions(client: TestClient, headers: dict[str, str]) -> list[dict[str, Any]]:
    response = client.get("/v1/transactions", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["items"]


def _set_usd_rate(app: FastAPI, clock: FrozenClock, rate: str = "4000") -> None:
    with app.state.session_factory() as session:
        rates = ExchangeRateService(rates=SqlAlchemyExchangeRateRepository(session), clock=clock)
        rates.set_manual_rate("USD", date(2026, 1, 1), rate)
        session.commit()


def _usd_wallet(client: TestClient, headers: dict[str, str]) -> int:
    wallet = create_account(
        client,
        headers,
        name="Billetera USD",
        type="digital_wallet",
        currency="USD",
        aliases=["billetera"],
    )
    return int(wallet["id"])


@pytest.fixture
def accounts(client: TestClient, user_headers: dict[str, str]) -> dict[str, int]:
    bank = create_account(client, user_headers, name="Banco A")
    cash = create_account(client, user_headers, name="Efectivo", type="cash")
    card = create_account(
        client,
        user_headers,
        name="Tarjeta Visa",
        type="credit_card",
        aliases=["Visa Banco A", "bdb"],
    )
    return {"bank": bank["id"], "cash": cash["id"], "card": card["id"]}


@pytest.fixture
def key(client: TestClient, user_headers: dict[str, str]) -> dict[str, str]:
    """An API key that can record and read movements."""
    return _key(client, user_headers, "transactions:write", "transactions:read")


def test_text_entry_records_an_expense_and_answers_for_siri(
    client: TestClient, accounts: dict[str, int], key: dict[str, str]
) -> None:
    body = _quick(client, key, text="45k almuerzo bdb")

    assert body["confirmation"] == "Listo: 45.000 pesos en Restaurantes con Tarjeta Visa."
    assert body["parsed"] == {
        "kind": "expense",
        "amount": "45000",
        "currency": "COP",
        "occurred_on": "2026-01-15",
        "description": "Almuerzo",
        "payee": None,
        "account_id": accounts["card"],
        "account_name": "Tarjeta Visa",
        "account_match": "alias",
        "category_id": body["parsed"]["category_id"],
        "category_name": "Restaurantes",
        "category_match": "keyword",
        "to_account_id": None,
        "to_account_name": None,
        "to_amount": None,
        "to_currency": None,
        "amount_estimated": False,
        "to_amount_estimated": False,
        "low_confidence": False,
    }
    transaction = body["transaction"]
    assert transaction["source"] == "quick_entry"
    assert transaction["kind"] == "expense"
    assert transaction["description"] == "Almuerzo"
    assert transaction["category_id"] == body["parsed"]["category_id"]
    assert transaction["entries"] == [
        {
            "account_id": accounts["card"],
            "currency": "COP",
            "amount": "-45000",
            "amount_base": "-45000",
        }
    ]
    assert [item["id"] for item in _transactions(client, key)] == [transaction["id"]]


def test_dictated_text_with_a_built_in_alias(
    client: TestClient, accounts: dict[str, int], key: dict[str, str]
) -> None:
    body = _quick(client, key, text="45 mil almuerzo con la visa.")

    assert body["parsed"]["account_id"] == accounts["card"]
    assert body["parsed"]["description"] == "Almuerzo"
    assert body["parsed"]["amount"] == "45000"


def test_income_keywords_record_income_and_never_default_to_a_card(
    client: TestClient, accounts: dict[str, int], key: dict[str, str]
) -> None:
    body = _quick(client, key, text="2.500.000 salario")

    assert body["parsed"]["kind"] == "income"
    assert body["parsed"]["category_name"] == "Salario"
    assert body["parsed"]["account_id"] == accounts["bank"]
    assert body["parsed"]["account_match"] == "default"
    assert body["confirmation"] == (
        "Listo: ingreso de 2.500.000 pesos en Salario a Banco A. "
        "No estoy seguro de la cuenta; revísala en la app."
    )
    assert body["transaction"]["entries"][0]["amount"] == "2500000"


def test_the_default_account_is_the_most_recently_used_one(
    client: TestClient, user_headers: dict[str, str], accounts: dict[str, int], key: dict[str, str]
) -> None:
    assert _quick(client, key, text="5k almuerzo")["parsed"]["account_id"] == accounts["bank"]
    create_transaction(
        client,
        user_headers,
        kind="expense",
        account_id=accounts["cash"],
        category_id=category_id(client, user_headers, "Alimentación", "Mercado"),
        amount="1000",
    )

    body = _quick(client, key, text="20k almuerzo")

    assert body["parsed"]["account_id"] == accounts["cash"]
    assert body["parsed"]["low_confidence"] is True


def test_the_category_comes_from_history_when_no_keyword_matches(
    client: TestClient, user_headers: dict[str, str], accounts: dict[str, int], key: dict[str, str]
) -> None:
    hobbies = category_id(client, user_headers, "Entretenimiento", "Hobbies")
    groceries = category_id(client, user_headers, "Alimentación", "Mercado")
    for category, description in ((hobbies, "Tienda Ejemplo"), (hobbies, "TIENDA EJEMPLO")):
        create_transaction(
            client,
            user_headers,
            kind="expense",
            account_id=accounts["bank"],
            category_id=category,
            amount="1000",
            description=description,
        )
    create_transaction(
        client,
        user_headers,
        kind="expense",
        account_id=accounts["bank"],
        category_id=groceries,
        amount="1000",
        description="Otra cosa",
        payee="Tienda Ejemplo",
    )

    body = _quick(client, key, text="30k tienda ejemplo efectivo")

    assert body["parsed"]["category_id"] == hobbies
    assert body["parsed"]["category_match"] == "history"
    assert body["parsed"]["account_id"] == accounts["cash"]
    assert body["confirmation"] == "Listo: 30.000 pesos en Hobbies con Efectivo."


def test_unknown_categories_fall_back_to_otros_gastos(
    client: TestClient, accounts: dict[str, int], key: dict[str, str]
) -> None:
    body = _quick(client, key, text="20k cosas varias efectivo")

    assert body["parsed"]["category_name"] == "Otros gastos"
    assert body["parsed"]["category_match"] == "fallback"
    assert body["parsed"]["description"] == "Cosas varias"
    assert body["confirmation"] == (
        "Listo: 20.000 pesos en Otros gastos con Efectivo. "
        "No estoy seguro de la categoría; revísala en la app."
    )

    both = _quick(client, key, text="20k cosas")
    assert both["confirmation"].endswith(
        "No estoy seguro de la categoría ni de la cuenta; revísalas en la app."
    )


def test_an_entry_with_only_an_amount_uses_the_category_as_description(
    client: TestClient, accounts: dict[str, int], key: dict[str, str]
) -> None:
    body = _quick(client, key, text="15k visa")

    assert body["parsed"]["description"] == "Otros gastos"


def test_wallet_purchases_use_the_card_name(
    client: TestClient, accounts: dict[str, int], key: dict[str, str]
) -> None:
    body = _quick(
        client,
        key,
        amount="$45.000,00",
        merchant="Restaurante Ejemplo",
        card="Visa Banco A",
        date="2026-01-14",
    )

    assert body["confirmation"] == "Listo: 45.000 pesos en Restaurantes con Tarjeta Visa."
    parsed = body["parsed"]
    assert (parsed["kind"], parsed["account_id"], parsed["account_match"]) == (
        "expense",
        accounts["card"],
        "alias",
    )
    assert parsed["occurred_on"] == "2026-01-14"
    assert body["transaction"]["payee"] == "Restaurante Ejemplo"
    assert body["transaction"]["description"] == "Restaurante Ejemplo"


def test_wallet_purchases_with_english_amounts_and_unknown_cards(
    client: TestClient, user_headers: dict[str, str], accounts: dict[str, int], key: dict[str, str]
) -> None:
    clothes = category_id(client, user_headers, "Personal", "Ropa")
    create_transaction(
        client,
        user_headers,
        kind="expense",
        account_id=accounts["bank"],
        category_id=clothes,
        amount="1000",
        description="Compra",
        payee="Almacén Ejemplo",
    )

    body = _quick(client, key, amount="45,000.00", merchant="ALMACEN EJEMPLO", card="Otra")

    assert body["parsed"]["amount"] == "45000"
    assert body["parsed"]["category_id"] == clothes
    assert body["parsed"]["category_match"] == "history"
    assert body["parsed"]["account_match"] == "default"
    assert body["parsed"]["account_id"] == accounts["bank"]


def test_wallet_purchases_never_become_income(
    client: TestClient, accounts: dict[str, int], key: dict[str, str]
) -> None:
    body = _quick(client, key, amount="10.000", merchant="Salario")

    assert body["parsed"]["kind"] == "expense"
    assert body["parsed"]["category_name"] == "Otros gastos"


def test_usd_accounts_get_amounts_in_dollars(
    client: TestClient,
    app: FastAPI,
    clock: FrozenClock,
    user_headers: dict[str, str],
    key: dict[str, str],
) -> None:
    _set_usd_rate(app, clock)
    _usd_wallet(client, user_headers)

    body = _quick(client, key, text="12,99 netflix billetera")

    assert body["confirmation"] == "Listo: 12,99 dólares en Suscripciones con Billetera USD."
    assert body["transaction"]["entries"][0]["amount"] == "-12.99"
    assert body["transaction"]["entries"][0]["amount_base"] == "-51960"


def test_the_default_account_stays_in_the_base_currency(
    client: TestClient,
    app: FastAPI,
    clock: FrozenClock,
    user_headers: dict[str, str],
    accounts: dict[str, int],
    key: dict[str, str],
) -> None:
    _set_usd_rate(app, clock)
    wallet = _usd_wallet(client, user_headers)
    create_transaction(
        client,
        user_headers,
        kind="expense",
        account_id=wallet,
        category_id=category_id(client, user_headers, "Alimentación", "Mercado"),
        amount="10",
    )

    body = _quick(client, key, text="45 mil almuerzo")

    assert body["parsed"]["account_id"] == accounts["bank"]
    assert (body["parsed"]["amount"], body["parsed"]["currency"]) == ("45000", "COP")
    assert body["confirmation"] == (
        "Listo: 45.000 pesos en Restaurantes con Banco A. "
        "No estoy seguro de la cuenta; revísala en la app."
    )


@pytest.mark.parametrize("text", ["12,99 dólares netflix", "netflix 12,99 usd", "US$12,99 netflix"])
def test_dollar_words_default_to_a_usd_account(
    client: TestClient,
    app: FastAPI,
    clock: FrozenClock,
    user_headers: dict[str, str],
    accounts: dict[str, int],
    key: dict[str, str],
    text: str,
) -> None:
    _set_usd_rate(app, clock)
    wallet = _usd_wallet(client, user_headers)

    body = _quick(client, key, text=text)

    assert body["parsed"]["account_id"] == wallet
    assert (body["parsed"]["amount"], body["parsed"]["currency"]) == ("12.99", "USD")
    assert body["parsed"]["description"] == "Netflix"
    assert body["confirmation"].startswith(
        "Listo: 12,99 dólares en Suscripciones con Billetera USD."
    )


def _pesos_only(account: str) -> str:
    return f"La cuenta {account} es en pesos; dime el monto en pesos."


def _dollars_only(account: str) -> str:
    return f"La cuenta {account} es en dólares; dime el monto en dólares."


def test_an_amount_tagged_with_the_account_currency_is_recorded(
    client: TestClient, accounts: dict[str, int], key: dict[str, str]
) -> None:
    body = _quick(client, key, text="45 mil pesos almuerzo visa")

    assert (body["parsed"]["account_id"], body["parsed"]["amount"]) == (accounts["card"], "45000")
    assert body["parsed"]["description"] == "Almuerzo"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        # A named account always wins, so the amount cannot be reinterpreted in its currency.
        ("5 mil dólares propina efectivo", _pesos_only("Efectivo")),
        ("20 mil pesos netflix billetera", _dollars_only("Billetera USD")),
    ],
)
def test_amounts_tagged_with_another_currency_than_the_account_are_rejected(
    client: TestClient,
    user_headers: dict[str, str],
    accounts: dict[str, int],
    key: dict[str, str],
    text: str,
    message: str,
) -> None:
    _usd_wallet(client, user_headers)

    response = _post(client, key, text=text)

    assert response.status_code == 422
    assert response.json()["error"]["message"] == message
    assert _transactions(client, key) == []


def test_a_dollar_amount_without_a_usd_account_is_rejected(
    client: TestClient, accounts: dict[str, int], key: dict[str, str]
) -> None:
    response = _post(client, key, text="12 dólares almuerzo")

    assert response.status_code == 422
    assert response.json()["error"]["message"] == _pesos_only("Banco A")


def test_wallet_purchases_with_unknown_cards_default_to_the_base_currency(
    client: TestClient,
    app: FastAPI,
    clock: FrozenClock,
    user_headers: dict[str, str],
    accounts: dict[str, int],
    key: dict[str, str],
) -> None:
    _set_usd_rate(app, clock)
    wallet = _usd_wallet(client, user_headers)
    create_transaction(
        client,
        user_headers,
        kind="expense",
        account_id=wallet,
        category_id=category_id(client, user_headers, "Alimentación", "Mercado"),
        amount="10",
    )

    pesos = _quick(client, key, amount="$45.000,00", merchant="Tienda Ejemplo", card="Otra")
    dollars = _quick(client, key, amount="US$12,99", merchant="Tienda Ejemplo", card="Otra")

    assert (pesos["parsed"]["account_id"], pesos["parsed"]["amount"]) == (accounts["bank"], "45000")
    assert (dollars["parsed"]["account_id"], dollars["parsed"]["amount"]) == (wallet, "12.99")


@pytest.mark.parametrize(
    ("amount", "card", "message"),
    [
        ("US$12,99", "Visa Banco A", _pesos_only("Tarjeta Visa")),
        ("COP 45.000,00", "Billetera", _dollars_only("Billetera USD")),
    ],
)
def test_wallet_amounts_tagged_with_another_currency_than_the_card_are_rejected(
    client: TestClient,
    user_headers: dict[str, str],
    accounts: dict[str, int],
    key: dict[str, str],
    amount: str,
    card: str,
    message: str,
) -> None:
    _usd_wallet(client, user_headers)

    response = _post(client, key, amount=amount, merchant="Tienda Ejemplo", card=card)

    assert response.status_code == 422
    assert response.json()["error"]["message"] == message
    assert _transactions(client, key) == []


# --- Transfers (text form only) -----------------------------------------------------------

TRANSFER_ACCOUNTS_MESSAGE = (
    "No identifiqué las dos cuentas de la transferencia. Prueba con «20 mil de nómina a ahorros»."
)
ACCOUNT_NAMES = {"bank": "Banco A", "cash": "Efectivo", "savings": "Ahorros"}


@pytest.fixture
def transfer_accounts(
    client: TestClient, user_headers: dict[str, str], accounts: dict[str, int]
) -> dict[str, int]:
    """The usual accounts plus a COP savings account and a USD investment account."""
    savings = create_account(client, user_headers, name="Ahorros", type="savings")
    investment = create_account(
        client, user_headers, name="Inversión USD", type="investment", currency="USD"
    )
    return {**accounts, "savings": savings["id"], "investment": investment["id"]}


def _entries(transaction: dict[str, Any]) -> set[tuple[int, str, str, str]]:
    return {
        (entry["account_id"], entry["currency"], entry["amount"], entry["amount_base"])
        for entry in transaction["entries"]
    }


@pytest.mark.parametrize(
    ("text", "source", "destination", "description"),
    [
        ("20 mil transferidos de Banco A hacia Ahorros", "bank", "savings", ""),
        ("transferí 20 mil a ahorros desde banco a", "bank", "savings", ""),
        # Without markers, the first account mentioned is the source.
        ("transferencia 20k ahorros efectivo", "savings", "cash", ""),
        # A weak word ("moví") with two accounts is a transfer too.
        ("moví 20k del efectivo a mi cuenta de ahorros", "cash", "savings", ""),
        ("traslado de 20 mil de banco a a ahorros para el arriendo", "bank", "savings", "Arriendo"),
    ],
)
def test_text_transfers_between_accounts_in_the_same_currency(
    client: TestClient,
    transfer_accounts: dict[str, int],
    key: dict[str, str],
    text: str,
    source: str,
    destination: str,
    description: str,
) -> None:
    body = _quick(client, key, text=text)

    source_name, destination_name = ACCOUNT_NAMES[source], ACCOUNT_NAMES[destination]
    assert body["confirmation"] == (
        f"Listo: transferencia de 20.000 pesos de {source_name} a {destination_name}."
    )
    parsed = body["parsed"]
    assert parsed["kind"] == "transfer"
    assert (parsed["account_id"], parsed["account_name"]) == (
        transfer_accounts[source],
        source_name,
    )
    assert (parsed["to_account_id"], parsed["to_account_name"]) == (
        transfer_accounts[destination],
        destination_name,
    )
    assert (parsed["amount"], parsed["currency"]) == ("20000", "COP")
    assert (parsed["to_amount"], parsed["to_currency"]) == ("20000", "COP")
    assert parsed["description"] == (description or f"Transferencia a {destination_name}")
    assert parsed["payee"] is None
    assert (parsed["category_id"], parsed["category_name"], parsed["category_match"]) == (
        None,
        None,
        None,
    )
    assert (parsed["to_amount_estimated"], parsed["low_confidence"]) == (False, False)
    transaction = body["transaction"]
    assert (transaction["kind"], transaction["source"], transaction["category_id"]) == (
        "transfer",
        "quick_entry",
        None,
    )
    assert transaction["description"] == parsed["description"]
    assert _entries(transaction) == {
        (transfer_accounts[source], "COP", "-20000", "-20000"),
        (transfer_accounts[destination], "COP", "20000", "20000"),
    }


def test_a_second_amount_is_ignored_when_both_accounts_share_the_currency(
    client: TestClient, transfer_accounts: dict[str, int], key: dict[str, str]
) -> None:
    body = _quick(client, key, text="transferí 20 mil de banco a a ahorros, recibí 25 mil")

    assert (body["parsed"]["amount"], body["parsed"]["to_amount"]) == ("20000", "20000")
    assert _entries(body["transaction"]) == {
        (transfer_accounts["bank"], "COP", "-20000", "-20000"),
        (transfer_accounts["savings"], "COP", "20000", "20000"),
    }


@pytest.mark.parametrize("received", ["recibí 480 dólares", "480 usd"])
def test_cross_currency_transfers_take_the_received_amount_from_the_text(
    client: TestClient, transfer_accounts: dict[str, int], key: dict[str, str], received: str
) -> None:
    body = _quick(client, key, text=f"transferí 2 millones de Banco A a Inversión USD, {received}")

    assert body["confirmation"] == (
        "Listo: transferencia de 2.000.000 pesos de Banco A a Inversión USD; "
        "recibes 480,00 dólares."
    )
    parsed = body["parsed"]
    assert (parsed["amount"], parsed["currency"]) == ("2000000", "COP")
    assert (parsed["to_account_id"], parsed["to_amount"], parsed["to_currency"]) == (
        transfer_accounts["investment"],
        "480",
        "USD",
    )
    assert parsed["description"] == "Transferencia a Inversión USD"
    assert (parsed["to_amount_estimated"], parsed["low_confidence"]) == (False, False)
    # No exchange rate needed: the USD leg takes the pesos actually paid.
    assert _entries(body["transaction"]) == {
        (transfer_accounts["bank"], "COP", "-2000000", "-2000000"),
        (transfer_accounts["investment"], "USD", "480", "2000000"),
    }


def test_cross_currency_transfers_estimate_the_received_amount_with_the_day_rate(
    client: TestClient,
    app: FastAPI,
    clock: FrozenClock,
    transfer_accounts: dict[str, int],
    key: dict[str, str],
) -> None:
    _set_usd_rate(app, clock, "4100.50")

    to_dollars = _quick(client, key, text="transferí 2 millones de Banco A a Inversión USD")
    to_pesos = _quick(client, key, text="transferí 12,34 de Inversión USD a Banco A")

    # 2,000,000 / 4,100.50 = 487.7454…, rounded half up to cents.
    assert to_dollars["confirmation"] == (
        "Listo: transferencia de 2.000.000 pesos de Banco A a Inversión USD; "
        "recibes 487,75 dólares. Es un estimado con la TRM del día; ajústalo en la app."
    )
    parsed = to_dollars["parsed"]
    assert (parsed["to_amount"], parsed["to_currency"]) == ("487.75", "USD")
    assert (parsed["to_amount_estimated"], parsed["low_confidence"]) == (True, True)
    assert _entries(to_dollars["transaction"]) == {
        (transfer_accounts["bank"], "COP", "-2000000", "-2000000"),
        (transfer_accounts["investment"], "USD", "487.75", "2000000"),
    }
    # 12.34 × 4,100.50 = 50,600.17, rounded half up to whole pesos.
    assert (to_pesos["parsed"]["amount"], to_pesos["parsed"]["currency"]) == ("12.34", "USD")
    assert (to_pesos["parsed"]["to_amount"], to_pesos["parsed"]["to_currency"]) == (
        "50600",
        "COP",
    )
    assert to_pesos["confirmation"] == (
        "Listo: transferencia de 12,34 dólares de Inversión USD a Banco A; "
        "recibes 50.600 pesos. Es un estimado con la TRM del día; ajústalo en la app."
    )


@pytest.mark.parametrize(
    "text",
    [
        "transferí 2 millones de Banco A a Inversión USD",
        "transferí 100 dólares de Banco A a Inversión USD",
    ],
)
def test_cross_currency_transfers_without_a_rate_ask_for_the_received_amount(
    client: TestClient, transfer_accounts: dict[str, int], key: dict[str, str], text: str
) -> None:
    response = _post(client, key, text=text)

    assert response.status_code == 422
    assert response.json()["error"]["message"] == (
        "No hay TRM para esa fecha. Dime cuánto recibiste, por ejemplo «… recibí 480 dólares»."
    )
    assert _transactions(client, key) == []


def test_an_amount_in_the_destination_currency_is_what_arrives(
    client: TestClient,
    app: FastAPI,
    clock: FrozenClock,
    transfer_accounts: dict[str, int],
    key: dict[str, str],
) -> None:
    _set_usd_rate(app, clock, "4100.50")

    estimated = _quick(client, key, text="transferí 100 dólares de banco a a inversión usd")
    explicit = _quick(
        client, key, text="transferí 480 dólares de banco a a inversión usd por 2 millones de pesos"
    )

    # 100 × 4,100.50 = 410,050 pesos sent.
    assert estimated["confirmation"] == (
        "Listo: transferencia de 410.050 pesos de Banco A a Inversión USD; "
        "recibes 100,00 dólares. Es un estimado con la TRM del día; ajústalo en la app."
    )
    parsed = estimated["parsed"]
    assert (parsed["amount"], parsed["currency"]) == ("410050", "COP")
    assert (parsed["to_amount"], parsed["to_currency"]) == ("100", "USD")
    assert (
        parsed["amount_estimated"],
        parsed["to_amount_estimated"],
        parsed["low_confidence"],
    ) == (True, False, True)
    assert _entries(estimated["transaction"]) == {
        (transfer_accounts["bank"], "COP", "-410050", "-410050"),
        (transfer_accounts["investment"], "USD", "100", "410050"),
    }

    assert explicit["confirmation"] == (
        "Listo: transferencia de 2.000.000 pesos de Banco A a Inversión USD; "
        "recibes 480,00 dólares."
    )
    parsed = explicit["parsed"]
    assert (parsed["amount"], parsed["to_amount"]) == ("2000000", "480")
    assert parsed["description"] == "Transferencia a Inversión USD"
    assert (
        parsed["amount_estimated"],
        parsed["to_amount_estimated"],
        parsed["low_confidence"],
    ) == (False, False, False)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        # Both accounts are in pesos: dollars cannot leave either of them.
        ("transferí 100 dólares de banco a a ahorros", _pesos_only("Banco A")),
        # The received amount must be in the destination's currency.
        (
            "transferí 2 millones de banco a a inversión usd, recibí 480 mil pesos",
            _dollars_only("Inversión USD"),
        ),
    ],
)
def test_transfer_amounts_tagged_with_the_wrong_currency_are_rejected(
    client: TestClient,
    transfer_accounts: dict[str, int],
    key: dict[str, str],
    text: str,
    message: str,
) -> None:
    response = _post(client, key, text=text)

    assert response.status_code == 422
    assert response.json()["error"]["message"] == message
    assert _transactions(client, key) == []


@pytest.mark.parametrize("text", ["transferí 20 mil a ahorros", "transferencia de 50k"])
def test_a_transfer_word_without_two_accounts_gets_a_message_siri_can_read(
    client: TestClient, transfer_accounts: dict[str, int], key: dict[str, str], text: str
) -> None:
    response = _post(client, key, text=text)

    assert response.status_code == 422
    assert response.json()["error"]["message"] == TRANSFER_ACCOUNTS_MESSAGE
    assert _transactions(client, key) == []


def test_weak_transfer_words_with_one_account_are_ordinary_entries(
    client: TestClient, transfer_accounts: dict[str, int], key: dict[str, str]
) -> None:
    body = _quick(client, key, text="pasé por el super 20 mil con la visa")

    assert body["confirmation"] == "Listo: 20.000 pesos en Mercado con Tarjeta Visa."
    parsed = body["parsed"]
    assert (parsed["kind"], parsed["account_id"], parsed["to_account_id"]) == (
        "expense",
        transfer_accounts["card"],
        None,
    )


def test_wallet_purchases_never_become_transfers(
    client: TestClient, transfer_accounts: dict[str, int], key: dict[str, str]
) -> None:
    body = _quick(
        client,
        key,
        amount="20.000",
        merchant="Transferencia de Banco A a Ahorros",
        card="Visa Banco A",
    )

    parsed = body["parsed"]
    assert (parsed["kind"], parsed["account_id"], parsed["to_account_id"]) == (
        "expense",
        transfer_accounts["card"],
        None,
    )
    assert body["transaction"]["kind"] == "expense"


def test_preview_interprets_transfers_without_recording(
    client: TestClient, transfer_accounts: dict[str, int], key: dict[str, str]
) -> None:
    response = _post(
        client, key, path="/v1/quick-entries/preview", text="transferí 20 mil de banco a a ahorros"
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["confirmation"] == "Listo: transferencia de 20.000 pesos de Banco A a Ahorros."
    assert body["parsed"]["kind"] == "transfer"
    assert _transactions(client, key) == []


def test_archived_accounts_are_ignored(
    client: TestClient, user_headers: dict[str, str], accounts: dict[str, int], key: dict[str, str]
) -> None:
    client.post(f"/v1/accounts/{accounts['card']}/archive", headers=user_headers)

    body = _quick(client, key, text="10k almuerzo bdb")

    assert body["parsed"]["account_id"] == accounts["bank"]
    assert body["parsed"]["account_match"] == "default"


def test_preview_parses_without_recording(
    client: TestClient, accounts: dict[str, int], key: dict[str, str]
) -> None:
    response = _post(client, key, path="/v1/quick-entries/preview", text="45k almuerzo bdb")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["confirmation"] == "Listo: 45.000 pesos en Restaurantes con Tarjeta Visa."
    assert body["parsed"]["account_id"] == accounts["card"]
    assert "transaction" not in body
    assert _transactions(client, key) == []


def test_a_repeated_idempotency_key_returns_the_first_response(
    client: TestClient, accounts: dict[str, int], key: dict[str, str]
) -> None:
    first = _post(client, key, idempotency_key="shortcut-001", text="45k almuerzo bdb")
    again = _post(client, key, idempotency_key="shortcut-001", text="45k almuerzo bdb")

    assert first.status_code == again.status_code == 201
    assert again.json() == first.json()
    assert again.headers["idempotent-replayed"] == "true"
    assert "idempotent-replayed" not in first.headers
    assert len(_transactions(client, key)) == 1


def test_an_idempotency_key_cannot_be_reused_for_another_request(
    client: TestClient, accounts: dict[str, int], key: dict[str, str]
) -> None:
    _post(client, key, idempotency_key="shortcut-001", text="45k almuerzo bdb")

    response = _post(client, key, idempotency_key="shortcut-001", text="46k almuerzo bdb")

    assert response.status_code == 422
    assert response.json()["error"]["message"] == (
        "This Idempotency-Key was already used with a different request"
    )
    assert len(_transactions(client, key)) == 1


def test_idempotency_keys_expire_after_a_day(
    client: TestClient, accounts: dict[str, int], key: dict[str, str], clock: FrozenClock
) -> None:
    first = _post(client, key, idempotency_key="shortcut-001", text="45k almuerzo bdb").json()
    clock.advance(timedelta(hours=24))

    second = _post(client, key, idempotency_key="shortcut-001", text="45k almuerzo bdb")

    assert second.status_code == 201
    assert second.json()["transaction"]["id"] != first["transaction"]["id"]
    assert len(_transactions(client, key)) == 2


def test_idempotency_keys_are_per_user(
    client: TestClient, accounts: dict[str, int], key: dict[str, str], create_user: UserFactory
) -> None:
    create_user("other@example.com")
    other = auth_headers(client, "other@example.com")
    create_account(client, other, name="Banco B")

    mine = _post(client, key, idempotency_key="same", text="45k almuerzo")
    theirs = _post(client, other, idempotency_key="same", text="45k almuerzo")

    assert mine.status_code == theirs.status_code == 201
    assert "idempotent-replayed" not in theirs.headers
    assert theirs.json()["parsed"]["account_name"] == "Banco B"


def test_requests_without_an_idempotency_key_are_not_deduplicated(
    client: TestClient, accounts: dict[str, int], key: dict[str, str]
) -> None:
    _quick(client, key, text="45k almuerzo")
    _quick(client, key, text="45k almuerzo")

    assert len(_transactions(client, key)) == 2


@pytest.mark.parametrize("value", ["", "has space", "x" * 256])
def test_malformed_idempotency_keys_are_rejected(
    client: TestClient, accounts: dict[str, int], key: dict[str, str], value: str
) -> None:
    response = client.post(
        "/v1/quick-entries",
        json={"text": "45k almuerzo"},
        headers={**key, "Idempotency-Key": value},
    )

    assert response.status_code == 422


def test_quick_entries_need_the_transactions_write_scope(
    client: TestClient, user_headers: dict[str, str], accounts: dict[str, int]
) -> None:
    reader = _key(client, user_headers, "transactions:read", "reports:read")

    assert _post(client, reader, text="45k almuerzo").status_code == 403
    assert _post(client, reader, path="/v1/quick-entries/preview", text="45k").status_code == 403
    # Sessions can use it too (e.g. the app, later).
    assert _quick(client, user_headers, text="45k almuerzo")["transaction"]["source"] == (
        "quick_entry"
    )
    assert client.post("/v1/quick-entries", json={"text": "45k"}).status_code == 401


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"text": "45k almuerzo", "amount": "45000"},
        {"merchant": "Tienda", "card": "Visa"},
        {"text": "45k almuerzo", "notes": "x"},
        {"amount": 45000},
        {"text": "x" * 501},
    ],
)
def test_malformed_requests_are_rejected(
    client: TestClient, accounts: dict[str, int], key: dict[str, str], body: dict[str, Any]
) -> None:
    assert client.post("/v1/quick-entries", json=body, headers=key).status_code == 422


@pytest.mark.parametrize(
    "body",
    [
        {"text": "almuerzo con la visa"},
        {"text": "   "},
        {"text": "0 almuerzo"},
        {"amount": "gratis", "merchant": "Tienda"},
    ],
)
def test_entries_without_an_amount_get_a_message_siri_can_read(
    client: TestClient, accounts: dict[str, int], key: dict[str, str], body: dict[str, Any]
) -> None:
    response = client.post("/v1/quick-entries", json=body, headers=key)

    assert response.status_code == 422
    assert response.json()["error"]["message"] == NO_AMOUNT


def test_users_without_accounts_are_told_to_create_one(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    response = _post(client, user_headers, text="45k almuerzo")

    assert response.status_code == 422
    assert response.json()["error"]["message"] == "No tienes cuentas activas. Crea una en la app."


def test_a_concurrent_request_with_the_same_key_is_a_conflict(
    app: FastAPI, clock: FrozenClock, create_user: UserFactory
) -> None:
    user = create_user("user@example.com")
    fields = {
        "user_id": user.id,
        "scope": "quick-entries",
        "key": "shortcut-001",
        "request_hash": "0" * 64,
        "status_code": 201,
        "body": "{}",
        "expires_at": clock.now() + timedelta(hours=24),
        "now": clock.now(),
    }
    with app.state.session_factory() as session:
        SqlAlchemyIdempotencyStore(session).add(**fields)
        session.commit()

    with app.state.session_factory() as session, pytest.raises(ConflictError):
        SqlAlchemyIdempotencyStore(session).add(**fields)
