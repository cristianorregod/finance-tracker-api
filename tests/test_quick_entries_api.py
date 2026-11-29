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

    assert body["confirmation"] == "Listo: $ 45.000 en Restaurantes con Tarjeta Visa."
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
        "Listo: ingreso de $ 2.500.000 en Salario a Banco A. "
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
    assert body["confirmation"] == "Listo: $ 30.000 en Hobbies con Efectivo."


def test_unknown_categories_fall_back_to_otros_gastos(
    client: TestClient, accounts: dict[str, int], key: dict[str, str]
) -> None:
    body = _quick(client, key, text="20k cosas varias efectivo")

    assert body["parsed"]["category_name"] == "Otros gastos"
    assert body["parsed"]["category_match"] == "fallback"
    assert body["parsed"]["description"] == "Cosas varias"
    assert body["confirmation"] == (
        "Listo: $ 20.000 en Otros gastos con Efectivo. "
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

    assert body["confirmation"] == "Listo: $ 45.000 en Restaurantes con Tarjeta Visa."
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
    with app.state.session_factory() as session:
        rates = ExchangeRateService(rates=SqlAlchemyExchangeRateRepository(session), clock=clock)
        rates.set_manual_rate("USD", date(2026, 1, 1), "4000")
        session.commit()
    create_account(
        client,
        user_headers,
        name="Billetera USD",
        type="digital_wallet",
        currency="USD",
        aliases=["billetera"],
    )

    body = _quick(client, key, text="12,99 netflix billetera")

    assert body["confirmation"] == "Listo: US$ 12,99 en Suscripciones con Billetera USD."
    assert body["transaction"]["entries"][0]["amount"] == "-12.99"
    assert body["transaction"]["entries"][0]["amount_base"] == "-51960"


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
    assert body["confirmation"] == "Listo: $ 45.000 en Restaurantes con Tarjeta Visa."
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
