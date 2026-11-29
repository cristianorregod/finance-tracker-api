from datetime import date
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import cli
from app.core.config import Settings
from app.currencies.infrastructure import SqlAlchemyExchangeRateRepository
from app.currencies.service import ExchangeRateService
from tests.support import (
    FakeTrmSource,
    FrozenClock,
    UserFactory,
    auth_headers,
    category_id,
    create_account,
    create_transaction,
    trm_quote,
)


def _set_rate(app: FastAPI, clock: FrozenClock, day: str, rate: str) -> None:
    """Store a USD rate directly (no revaluation), as setup."""
    with app.state.session_factory() as session:
        service = ExchangeRateService(rates=SqlAlchemyExchangeRateRepository(session), clock=clock)
        service.set_manual_rate("USD", date.fromisoformat(day), rate)
        session.commit()


def _get(client: TestClient, headers: dict[str, str], transaction_id: int) -> dict[str, Any]:
    response = client.get(f"/v1/transactions/{transaction_id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _post(client: TestClient, headers: dict[str, str], **fields: Any) -> Any:
    payload = {"description": "Test movement", "occurred_on": "2026-01-10", **fields}
    return client.post("/v1/transactions", json=payload, headers=headers)


def _entries(transaction: dict[str, Any]) -> list[tuple[int, str, str]]:
    return [
        (entry["account_id"], entry["amount"], entry["amount_base"])
        for entry in transaction["entries"]
    ]


@pytest.fixture
def ids(client: TestClient, user_headers: dict[str, str]) -> dict[str, int]:
    """Accounts and categories of the default user."""
    checking = create_account(client, user_headers, name="Checking")
    card = create_account(client, user_headers, name="Visa", type="credit_card")
    wallet = create_account(
        client, user_headers, name="USD Wallet", type="digital_wallet", currency="USD"
    )
    return {
        "checking": checking["id"],
        "card": card["id"],
        "wallet": wallet["id"],
        "groceries": category_id(client, user_headers, "Alimentación", "Mercado"),
        "food": category_id(client, user_headers, "Alimentación"),
        "restaurants": category_id(client, user_headers, "Alimentación", "Restaurantes"),
        "salary": category_id(client, user_headers, "Ingresos", "Salario"),
        "clothes": category_id(client, user_headers, "Personal", "Ropa"),
    }


@pytest.fixture
def other_headers(client: TestClient, create_user: UserFactory) -> dict[str, str]:
    create_user("other@example.com")
    return auth_headers(client, "other@example.com")


# --- Rules per kind -----------------------------------------------------------------------


def test_expense_records_one_negative_entry(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    response = _post(
        client,
        user_headers,
        kind="expense",
        account_id=ids["card"],
        category_id=ids["groceries"],
        amount="200000",
        description=" Weekly groceries ",
        payee="Supermarket",
        notes="Milk and bread",
        source_ref="legacy-42",
    )

    assert response.status_code == 201
    body = response.json()
    assert body == {
        "id": body["id"],
        "kind": "expense",
        "occurred_on": "2026-01-10",
        "description": "Weekly groceries",
        "payee": "Supermarket",
        "notes": "Milk and bread",
        "category_id": ids["groceries"],
        "group_id": None,
        "source": "manual",
        "source_ref": "legacy-42",
        "entries": [
            {
                "account_id": ids["card"],
                "currency": "COP",
                "amount": "-200000",
                "amount_base": "-200000",
            }
        ],
    }


def test_income_and_refund_record_positive_entries(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    income = create_transaction(
        client,
        user_headers,
        kind="income",
        account_id=ids["checking"],
        category_id=ids["salary"],
        amount="5000000",
    )
    refund = create_transaction(
        client,
        user_headers,
        kind="refund",
        account_id=ids["card"],
        category_id=ids["clothes"],
        amount="80000",
    )

    assert _entries(income) == [(ids["checking"], "5000000", "5000000")]
    assert _entries(refund) == [(ids["card"], "80000", "80000")]


def test_adjustments_take_a_signed_amount_and_no_category(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    adjustment = create_transaction(
        client, user_headers, kind="adjustment", account_id=ids["checking"], amount="-1500.50"
    )

    assert adjustment["category_id"] is None
    assert _entries(adjustment) == [(ids["checking"], "-1500.50", "-1500.50")]


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"kind": "expense", "category": "salary"}, "expense transactions need an expense"),
        ({"kind": "refund", "category": "salary"}, "refund transactions need an expense"),
        ({"kind": "income", "category": "groceries"}, "income transactions need an income"),
        ({"kind": "expense", "category": "groceries", "amount": "-5"}, "greater than zero"),
        ({"kind": "expense", "category": "groceries", "amount": "0"}, "greater than zero"),
        ({"kind": "expense", "category": "groceries", "amount": "1.234"}, "decimal places"),
        ({"kind": "expense", "category": "groceries", "description": " "}, "description"),
    ],
)
def test_categorized_rules(
    client: TestClient,
    user_headers: dict[str, str],
    ids: dict[str, int],
    fields: dict[str, Any],
    message: str,
) -> None:
    payload = {"amount": "1000", "account_id": ids["checking"], **fields}
    payload["category_id"] = ids[payload.pop("category")]

    response = _post(client, user_headers, **payload)

    assert response.status_code == 422
    assert message in response.json()["error"]["message"]


@pytest.mark.parametrize(
    "fields",
    [
        {"kind": "expense", "amount": "1000"},  # no category
        {"kind": "transfer", "amount": "1000", "category_id": 1},  # category forbidden
        {"kind": "adjustment", "amount": "1000", "category_id": 1},  # category forbidden
        {"kind": "loan", "amount": "1000"},
        {"kind": "expense", "amount": 1000, "category_id": 1},  # numbers are not accepted
    ],
)
def test_malformed_shapes_are_rejected(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int], fields: dict[str, Any]
) -> None:
    payload = {"account_id": ids["checking"], **fields}
    if payload["kind"] == "transfer":
        payload |= {"from_account_id": ids["checking"], "to_account_id": ids["card"]}
        del payload["account_id"]

    assert _post(client, user_headers, **payload).status_code == 422


def test_zero_adjustment_is_rejected(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    response = _post(
        client, user_headers, kind="adjustment", account_id=ids["checking"], amount="0"
    )

    assert response.status_code == 422
    assert "must not be zero" in response.json()["error"]["message"]


def test_archived_accounts_and_categories_accept_no_new_movements(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    client.post(f"/v1/accounts/{ids['card']}/archive", headers=user_headers)
    client.post(f"/v1/categories/{ids['restaurants']}/archive", headers=user_headers)

    on_archived_account = _post(
        client,
        user_headers,
        kind="expense",
        account_id=ids["card"],
        category_id=ids["groceries"],
        amount="1000",
    )
    on_archived_category = _post(
        client,
        user_headers,
        kind="expense",
        account_id=ids["checking"],
        category_id=ids["restaurants"],
        amount="1000",
    )

    assert on_archived_account.status_code == on_archived_category.status_code == 422
    assert "archived" in on_archived_account.json()["error"]["message"]
    assert "archived" in on_archived_category.json()["error"]["message"]


def test_other_users_accounts_and_categories_are_not_found(
    client: TestClient,
    user_headers: dict[str, str],
    other_headers: dict[str, str],
    ids: dict[str, int],
) -> None:
    foreign_account = create_account(client, other_headers, name="Other")
    foreign_category = category_id(client, other_headers, "Alimentación", "Mercado")

    account_response = _post(
        client,
        user_headers,
        kind="expense",
        account_id=foreign_account["id"],
        category_id=ids["groceries"],
        amount="1000",
    )
    category_response = _post(
        client,
        user_headers,
        kind="expense",
        account_id=ids["checking"],
        category_id=foreign_category,
        amount="1000",
    )

    assert account_response.status_code == category_response.status_code == 404
    assert account_response.json()["error"]["message"] == "Account not found"
    assert category_response.json()["error"]["message"] == "Category not found"


def test_occurred_on_defaults_to_today_in_the_users_timezone(
    client: TestClient, create_user: UserFactory
) -> None:
    # The frozen clock is 2026-01-15 12:00 UTC, already 2026-01-16 at UTC+14.
    create_user("ahead@example.com", timezone="Pacific/Kiritimati")
    headers = auth_headers(client, "ahead@example.com")
    account = create_account(client, headers)

    response = client.post(
        "/v1/transactions",
        json={
            "kind": "adjustment",
            "account_id": account["id"],
            "amount": "10",
            "description": "Today",
        },
        headers=headers,
    )

    assert response.json()["occurred_on"] == "2026-01-16"


# --- Transfers ----------------------------------------------------------------------------


def test_same_currency_transfer_moves_the_same_amount(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    payment = create_transaction(
        client,
        user_headers,
        kind="transfer",
        from_account_id=ids["checking"],
        to_account_id=ids["card"],
        amount="1500000",
        description="Card payment",
    )

    assert payment["category_id"] is None
    assert _entries(payment) == [
        (ids["checking"], "-1500000", "-1500000"),
        (ids["card"], "1500000", "1500000"),
    ]


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"to": "checking"}, "two different accounts"),
        ({"to_amount": "999"}, "to_amount must equal amount"),
        ({"amount": "-10"}, "greater than zero"),
        ({"to": "wallet"}, "to_amount is required"),
    ],
)
def test_transfer_rules(
    client: TestClient,
    user_headers: dict[str, str],
    ids: dict[str, int],
    fields: dict[str, Any],
    message: str,
) -> None:
    payload: dict[str, Any] = {
        "kind": "transfer",
        "from_account_id": ids["checking"],
        "to_account_id": ids[fields.pop("to", "card")],
        "amount": "1000",
        **fields,
    }

    response = _post(client, user_headers, **payload)

    assert response.status_code == 422
    assert message in response.json()["error"]["message"]


def test_cross_currency_transfer_implies_the_rate_paid(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    # No exchange rate is registered: the COP leg values the USD leg.
    purchase = create_transaction(
        client,
        user_headers,
        kind="transfer",
        from_account_id=ids["checking"],
        to_account_id=ids["wallet"],
        amount="4100000",
        to_amount="1000.00",
        description="Buy dollars",
    )
    sale = create_transaction(
        client,
        user_headers,
        kind="transfer",
        from_account_id=ids["wallet"],
        to_account_id=ids["checking"],
        amount="100",
        to_amount="395000",
        description="Sell dollars",
    )

    assert _entries(purchase) == [
        (ids["checking"], "-4100000", "-4100000"),
        (ids["wallet"], "1000", "4100000"),
    ]
    assert _entries(sale) == [
        (ids["wallet"], "-100", "-395000"),
        (ids["checking"], "395000", "395000"),
    ]


# --- Exchange rates -----------------------------------------------------------------------


def test_foreign_amounts_use_the_rate_of_the_day_or_the_previous_one(
    app: FastAPI,
    clock: FrozenClock,
    client: TestClient,
    user_headers: dict[str, str],
    ids: dict[str, int],
) -> None:
    _set_rate(app, clock, "2026-01-05", "4000")
    _set_rate(app, clock, "2026-01-09", "4100.50")

    expense = create_transaction(
        client,
        user_headers,
        kind="expense",
        account_id=ids["wallet"],
        category_id=ids["restaurants"],
        amount="25.00",
        occurred_on="2026-01-11",
    )
    income = create_transaction(
        client,
        user_headers,
        kind="income",
        account_id=ids["wallet"],
        category_id=ids["salary"],
        amount="3.25",
        occurred_on="2026-01-06",
    )

    assert _entries(expense) == [(ids["wallet"], "-25", "-102512.50")]
    assert _entries(income) == [(ids["wallet"], "3.25", "13000")]


def test_foreign_amounts_without_a_rate_are_rejected(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    response = _post(
        client,
        user_headers,
        kind="expense",
        account_id=ids["wallet"],
        category_id=ids["restaurants"],
        amount="25",
    )

    assert response.status_code == 422
    body = response.json()["error"]
    assert body["code"] == "exchange_rate_missing"
    assert "PUT /v1/exchange-rates/USD/2026-01-10" in body["message"]


# --- Read, update, delete -----------------------------------------------------------------


def test_patch_recomputes_the_entries(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    expense = create_transaction(
        client,
        user_headers,
        kind="expense",
        account_id=ids["card"],
        category_id=ids["groceries"],
        amount="200000",
    )

    response = client.patch(
        f"/v1/transactions/{expense['id']}",
        json={"amount": "180000", "account_id": ids["checking"], "payee": "Market"},
        headers=user_headers,
    )

    assert response.status_code == 200
    body = response.json()
    assert _entries(body) == [(ids["checking"], "-180000", "-180000")]
    assert (body["payee"], body["description"]) == ("Market", "Test movement")
    assert _get(client, user_headers, expense["id"]) == body


def test_patch_a_transfer_keeps_both_legs_consistent(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    payment = create_transaction(
        client,
        user_headers,
        kind="transfer",
        from_account_id=ids["checking"],
        to_account_id=ids["card"],
        amount="1500000",
    )

    response = client.patch(
        f"/v1/transactions/{payment['id']}", json={"amount": "1000000"}, headers=user_headers
    )

    assert _entries(response.json()) == [
        (ids["checking"], "-1000000", "-1000000"),
        (ids["card"], "1000000", "1000000"),
    ]


def test_patch_revalues_foreign_amounts_on_the_new_date(
    app: FastAPI,
    clock: FrozenClock,
    client: TestClient,
    user_headers: dict[str, str],
    ids: dict[str, int],
) -> None:
    _set_rate(app, clock, "2026-01-05", "4000")
    _set_rate(app, clock, "2026-01-09", "4200")
    expense = create_transaction(
        client,
        user_headers,
        kind="expense",
        account_id=ids["wallet"],
        category_id=ids["restaurants"],
        amount="10",
        occurred_on="2026-01-06",
    )

    response = client.patch(
        f"/v1/transactions/{expense['id']}",
        json={"occurred_on": "2026-01-09"},
        headers=user_headers,
    )

    assert _entries(expense) == [(ids["wallet"], "-10", "-40000")]
    assert _entries(response.json()) == [(ids["wallet"], "-10", "-42000")]


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"kind": "income"}, "Request validation failed"),
        ({"from_account_id": 1}, "from_account_id is not allowed for expense"),
        ({"category_id": None}, "category_id is required for expense"),
        ({"amount": None}, "Request validation failed"),
        ({"category": "salary"}, "expense transactions need an expense"),
    ],
)
def test_patch_validations(
    client: TestClient,
    user_headers: dict[str, str],
    ids: dict[str, int],
    fields: dict[str, Any],
    message: str,
) -> None:
    expense = create_transaction(
        client,
        user_headers,
        kind="expense",
        account_id=ids["checking"],
        category_id=ids["groceries"],
        amount="1000",
    )
    if "category" in fields:
        fields = {"category_id": ids[fields.pop("category")]}

    response = client.patch(f"/v1/transactions/{expense['id']}", json=fields, headers=user_headers)

    assert response.status_code == 422
    assert message in response.json()["error"]["message"]


def test_movements_on_archived_accounts_can_still_be_edited(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    expense = create_transaction(
        client,
        user_headers,
        kind="expense",
        account_id=ids["card"],
        category_id=ids["groceries"],
        amount="1000",
    )
    client.post(f"/v1/accounts/{ids['card']}/archive", headers=user_headers)
    client.post(f"/v1/accounts/{ids['checking']}/archive", headers=user_headers)
    url = f"/v1/transactions/{expense['id']}"

    edited = client.patch(url, json={"description": "Fixed typo"}, headers=user_headers)
    moved = client.patch(url, json={"account_id": ids["checking"]}, headers=user_headers)

    assert edited.status_code == 200
    assert moved.status_code == 422


def test_delete_one_transaction_or_its_whole_group(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    lines = [
        {"kind": "expense", "account_id": ids["card"], "category_id": category, "amount": amount}
        for category, amount in ((ids["groceries"], "150000"), (ids["clothes"], "50000"))
    ]
    batch = client.post(
        "/v1/transactions/batch",
        json={"transactions": [{**line, "description": "Store"} for line in lines]},
        headers=user_headers,
    ).json()
    first, second = (item["id"] for item in batch["transactions"])
    single = create_transaction(
        client, user_headers, kind="adjustment", account_id=ids["checking"], amount="5"
    )

    assert (
        client.delete(f"/v1/transactions/{single['id']}", headers=user_headers).status_code == 204
    )
    deleted = client.delete(
        f"/v1/transactions/{first}", params={"delete_group": "true"}, headers=user_headers
    )

    assert deleted.status_code == 204
    for transaction_id in (single["id"], first, second):
        response = client.get(f"/v1/transactions/{transaction_id}", headers=user_headers)
        assert response.status_code == 404


def test_delete_without_the_flag_keeps_the_rest_of_the_group(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    batch = client.post(
        "/v1/transactions/batch",
        json={
            "transactions": [
                {
                    "kind": "adjustment",
                    "account_id": ids["checking"],
                    "amount": "1",
                    "description": "A",
                },
                {
                    "kind": "adjustment",
                    "account_id": ids["checking"],
                    "amount": "2",
                    "description": "B",
                },
            ]
        },
        headers=user_headers,
    ).json()
    first, second = (item["id"] for item in batch["transactions"])

    client.delete(f"/v1/transactions/{first}", headers=user_headers)

    assert client.get(f"/v1/transactions/{second}", headers=user_headers).status_code == 200


def test_other_users_transactions_are_not_found(
    client: TestClient,
    user_headers: dict[str, str],
    other_headers: dict[str, str],
    ids: dict[str, int],
) -> None:
    mine = create_transaction(
        client, user_headers, kind="adjustment", account_id=ids["checking"], amount="10"
    )
    url = f"/v1/transactions/{mine['id']}"

    responses = [
        client.get(url, headers=other_headers),
        client.patch(url, json={"description": "Mine"}, headers=other_headers),
        client.delete(url, headers=other_headers),
    ]

    for response in responses:
        assert response.status_code == 404
        assert response.json()["error"]["message"] == "Transaction not found"
    assert client.get("/v1/transactions", headers=other_headers).json()["items"] == []
    assert _get(client, user_headers, mine["id"])["description"] == "Test movement"


# --- Batch --------------------------------------------------------------------------------


def test_batch_records_a_split_purchase_with_a_shared_group(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    response = client.post(
        "/v1/transactions/batch",
        json={
            "transactions": [
                {
                    "kind": "expense",
                    "account_id": ids["card"],
                    "category_id": ids["groceries"],
                    "amount": "150000",
                    "description": "Store: food",
                    "occurred_on": "2026-01-12",
                },
                {
                    "kind": "expense",
                    "account_id": ids["card"],
                    "category_id": ids["clothes"],
                    "amount": "50000",
                    "description": "Store: clothes",
                    "occurred_on": "2026-01-12",
                },
            ]
        },
        headers=user_headers,
    )

    assert response.status_code == 201
    body = response.json()
    assert len(body["transactions"]) == 2
    assert {item["group_id"] for item in body["transactions"]} == {body["group_id"]}
    page = client.get(
        "/v1/transactions", params={"group_id": body["group_id"]}, headers=user_headers
    ).json()
    assert len(page["items"]) == 2


def test_batch_is_atomic(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    response = client.post(
        "/v1/transactions/batch",
        json={
            "transactions": [
                {
                    "kind": "adjustment",
                    "account_id": ids["checking"],
                    "amount": "1",
                    "description": "Ok",
                },
                {
                    "kind": "expense",
                    "account_id": ids["checking"],
                    "category_id": ids["salary"],
                    "amount": "1",
                    "description": "Wrong category",
                },
            ]
        },
        headers=user_headers,
    )

    assert response.status_code == 422
    assert response.json()["error"]["message"].startswith("Transaction 2: ")
    assert client.get("/v1/transactions", headers=user_headers).json()["items"] == []


def test_batch_requires_at_least_one_transaction(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    response = client.post(
        "/v1/transactions/batch", json={"transactions": []}, headers=user_headers
    )

    assert response.status_code == 422


# --- Listing ------------------------------------------------------------------------------


@pytest.fixture
def ledger(client: TestClient, user_headers: dict[str, str], ids: dict[str, int]) -> dict[str, int]:
    """A small ledger to filter: name -> transaction id."""
    specs = {
        "salary": {
            "kind": "income",
            "account_id": ids["checking"],
            "category_id": ids["salary"],
            "amount": "5000000",
            "occurred_on": "2026-01-01",
            "description": "January salary",
        },
        "groceries": {
            "kind": "expense",
            "account_id": ids["card"],
            "category_id": ids["groceries"],
            "amount": "200000",
            "occurred_on": "2026-01-05",
            "description": "Groceries",
            "payee": "Corner Market",
        },
        "dinner": {
            "kind": "expense",
            "account_id": ids["card"],
            "category_id": ids["restaurants"],
            "amount": "90000",
            "occurred_on": "2026-01-05",
            "description": "Dinner",
            "notes": "Birthday 100% fun_night",
        },
        "payment": {
            "kind": "transfer",
            "from_account_id": ids["checking"],
            "to_account_id": ids["card"],
            "amount": "290000",
            "occurred_on": "2026-01-20",
            "description": "Card payment",
        },
        "refund": {
            "kind": "refund",
            "account_id": ids["card"],
            "category_id": ids["clothes"],
            "amount": "30000",
            "occurred_on": "2026-02-02",
            "description": "Returned shirt",
        },
    }
    return {
        name: create_transaction(client, user_headers, **spec)["id"] for name, spec in specs.items()
    }


def _list(client: TestClient, headers: dict[str, str], **params: Any) -> dict[str, Any]:
    response = client.get("/v1/transactions", params=params, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _names(page: dict[str, Any], ledger: dict[str, int]) -> list[str]:
    by_id = {transaction_id: name for name, transaction_id in ledger.items()}
    return [by_id[item["id"]] for item in page["items"]]


def test_list_orders_by_date_then_id_descending(
    client: TestClient, user_headers: dict[str, str], ledger: dict[str, int]
) -> None:
    page = _list(client, user_headers)

    assert _names(page, ledger) == ["refund", "payment", "dinner", "groceries", "salary"]
    assert page["next_cursor"] is None


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"from": "2026-01-05", "to": "2026-01-20"}, ["payment", "dinner", "groceries"]),
        ({"kind": "expense"}, ["dinner", "groceries"]),
        ({"q": "market"}, ["groceries"]),
        ({"q": "100%"}, ["dinner"]),
        ({"q": "1_0"}, []),  # "_" is literal, not a wildcard
        ({"min_amount": "90000", "max_amount": "200000"}, ["dinner", "groceries"]),
        ({"min_amount": "1000000"}, ["salary"]),
    ],
)
def test_list_filters(
    client: TestClient,
    user_headers: dict[str, str],
    ledger: dict[str, int],
    params: dict[str, str],
    expected: list[str],
) -> None:
    assert _names(_list(client, user_headers, **params), ledger) == expected


def test_list_filters_by_account_and_by_category_including_children(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int], ledger: dict[str, int]
) -> None:
    by_account = _list(client, user_headers, account_id=ids["checking"])
    by_group = _list(client, user_headers, category_id=ids["food"])
    by_child = _list(client, user_headers, category_id=ids["restaurants"])

    assert _names(by_account, ledger) == ["payment", "salary"]
    assert _names(by_group, ledger) == ["dinner", "groceries"]
    assert _names(by_child, ledger) == ["dinner"]


def test_list_paginates_with_a_cursor(
    client: TestClient, user_headers: dict[str, str], ledger: dict[str, int]
) -> None:
    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        params: dict[str, Any] = {"limit": 2}
        if cursor:
            params["cursor"] = cursor
        page = _list(client, user_headers, **params)
        seen += _names(page, ledger)
        pages += 1
        cursor = page["next_cursor"]
        if cursor is None:
            break

    assert pages == 3
    assert seen == ["refund", "payment", "dinner", "groceries", "salary"]


@pytest.mark.parametrize(
    "params",
    [
        {"cursor": "not-a-cursor"},
        {"limit": 101},
        {"limit": 0},
        {"from": "2026-02-01", "to": "2026-01-01"},
        {"min_amount": "-1"},
        {"min_amount": "abc"},
    ],
)
def test_list_rejects_invalid_parameters(
    client: TestClient, user_headers: dict[str, str], params: dict[str, Any]
) -> None:
    response = client.get("/v1/transactions", params=params, headers=user_headers)

    assert response.status_code == 422


def test_transactions_require_authentication(client: TestClient) -> None:
    assert client.get("/v1/transactions").status_code == 401
    assert client.post("/v1/transactions", json={}).status_code == 401


# --- Revaluation after rate corrections ---------------------------------------------------


@pytest.fixture
def usd_expenses(
    app: FastAPI,
    clock: FrozenClock,
    client: TestClient,
    user_headers: dict[str, str],
    ids: dict[str, int],
) -> dict[str, int]:
    _set_rate(app, clock, "2026-01-05", "4000")
    _set_rate(app, clock, "2026-01-12", "4300")
    return {
        day: create_transaction(
            client,
            user_headers,
            kind="expense",
            account_id=ids["wallet"],
            category_id=ids["restaurants"],
            amount="10",
            occurred_on=day,
        )["id"]
        for day in ("2026-01-06", "2026-01-09", "2026-01-12")
    }


def _base(client: TestClient, headers: dict[str, str], transaction_id: int) -> str:
    entries = _get(client, headers, transaction_id)["entries"]
    return str(entries[0]["amount_base"])


def test_putting_a_past_rate_revalues_the_movements_it_applies_to(
    client: TestClient,
    user_headers: dict[str, str],
    admin_headers: dict[str, str],
    usd_expenses: dict[str, int],
) -> None:
    response = client.put(
        "/v1/exchange-rates/USD/2026-01-08", json={"rate": "4100"}, headers=admin_headers
    )

    assert response.status_code == 200
    assert _base(client, user_headers, usd_expenses["2026-01-06"]) == "-40000"
    assert _base(client, user_headers, usd_expenses["2026-01-09"]) == "-41000"
    assert _base(client, user_headers, usd_expenses["2026-01-12"]) == "-43000"


def test_cli_recalculates_base_amounts(
    app: FastAPI,
    clock: FrozenClock,
    client: TestClient,
    settings: Settings,
    user_headers: dict[str, str],
    usd_expenses: dict[str, int],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_rate(app, clock, "2026-01-05", "3900")  # corrected without revaluing

    exit_code = cli.main(
        ["fx", "recalculate-base", "--currency", "usd", "--from", "2026-01-05"], settings=settings
    )

    assert exit_code == 0
    assert "Recalculated the base amounts of 2 USD movements" in capsys.readouterr().out
    assert _base(client, user_headers, usd_expenses["2026-01-06"]) == "-39000"
    assert _base(client, user_headers, usd_expenses["2026-01-12"]) == "-43000"


def test_trm_sync_revalues_movements_in_the_synced_range(
    client: TestClient,
    settings: Settings,
    user_headers: dict[str, str],
    usd_expenses: dict[str, int],
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = cli.main(
        ["fx", "sync-trm", "--from", "2026-01-09", "--to", "2026-01-09"],
        settings=settings,
        trm_source=FakeTrmSource([trm_quote("2026-01-09", "2026-01-09", "4150")]),
    )

    assert exit_code == 0
    assert "1 movements revalued" in capsys.readouterr().out
    assert _base(client, user_headers, usd_expenses["2026-01-09"]) == "-41500"
    assert _base(client, user_headers, usd_expenses["2026-01-06"]) == "-40000"
