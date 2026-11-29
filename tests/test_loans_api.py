from datetime import UTC, date, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.loans.domain import installment_due_on, installments_due
from tests.support import (
    FrozenClock,
    UserFactory,
    auth_headers,
    bearer,
    category_id,
    create_account,
    create_transaction,
)

# Today is Sunday 2026-11-29 in Bogotá.
TODAY = datetime(2026, 11, 29, 17, 0, tzinfo=UTC)


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(TODAY)


@pytest.fixture
def ids(client: TestClient, user_headers: dict[str, str]) -> dict[str, int]:
    def find(group: str, child: str | None = None) -> int:
        return category_id(client, user_headers, group, child)

    return {
        "bank": create_account(client, user_headers, name="Banco A", opening_balance="9000000")[
            "id"
        ],
        "vehicle": find("Créditos", "Vehículo"),
        "personal": find("Créditos", "Libre inversión"),
        "loans": find("Créditos"),
        "salary": find("Ingresos", "Salario"),
    }


def _vehicle_loan(ids: dict[str, int], **fields: Any) -> dict[str, Any]:
    return {
        "name": "Crédito vehículo",
        "installment_amount": "1200000",
        "installments_total": 60,
        "first_due_on": "2024-09-05",
        "category_id": ids["vehicle"],
        "account_id": ids["bank"],
        **fields,
    }


def _create(client: TestClient, headers: dict[str, str], payload: dict[str, Any]) -> Any:
    return client.post("/v1/loans", json=payload, headers=headers)


def _list(client: TestClient, headers: dict[str, str], **params: Any) -> dict[str, Any]:
    response = client.get("/v1/loans", params=params, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_recetario_4_5_vehicle_loan_card(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    net_worth = client.get("/v1/net-worth", headers=user_headers).json()
    create_transaction(
        client,
        user_headers,
        kind="expense",
        account_id=ids["bank"],
        category_id=ids["vehicle"],
        amount="1200000",
        occurred_on="2026-11-05",
    )
    after_payment = client.get("/v1/net-worth", headers=user_headers).json()

    # Step 1.
    created = _create(client, user_headers, _vehicle_loan(ids))

    assert created.status_code == 201, created.text
    # Step 2: seen on 29 Nov 2026.
    assert created.json() == {
        "id": created.json()["id"],
        "name": "Crédito vehículo",
        "installment_amount": "1200000",
        "installments_total": 60,
        "first_due_on": "2024-09-05",
        "category_id": ids["vehicle"],
        "category_name": "Vehículo",
        "account_id": ids["bank"],
        "is_archived": False,
        "paid": 27,
        "remaining": 33,
        "last_installment_on": "2029-08-05",
        "pending_amount": "39600000",
        "next_installment": {"number": 28, "due_on": "2026-12-05"},
        "last_due": {"number": 27, "due_on": "2026-11-05", "registered": True},
        "recurrence_id": None,
    }
    # Creating the card changes no balance and no net worth.
    assert int(net_worth["net_worth"]) - 1_200_000 == int(after_payment["net_worth"])
    assert client.get("/v1/net-worth", headers=user_headers).json() == after_payment


def test_a_missing_installment_is_flagged(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    # An October expense does not register November's installment.
    create_transaction(
        client,
        user_headers,
        kind="expense",
        account_id=ids["bank"],
        category_id=ids["vehicle"],
        amount="1200000",
        occurred_on="2026-10-05",
    )

    loan = _create(client, user_headers, _vehicle_loan(ids)).json()

    assert loan["last_due"] == {"number": 27, "due_on": "2026-11-05", "registered": False}


@pytest.mark.parametrize(
    ("first", "today", "total", "expected"),
    [
        ("2024-09-05", "2026-11-04", 60, 26),
        ("2024-09-05", "2026-11-05", 60, 27),
        ("2024-09-05", "2024-09-04", 60, 0),
        ("2024-09-05", "2024-09-05", 60, 1),
        ("2026-01-31", "2026-02-27", 12, 1),
        ("2026-01-31", "2026-02-28", 12, 2),
        ("2026-01-31", "2026-03-30", 12, 2),
        ("2026-01-31", "2026-03-31", 12, 3),
        ("2020-01-15", "2026-11-29", 3, 3),
    ],
)
def test_installments_are_counted_by_calendar(
    first: str, today: str, total: int, expected: int
) -> None:
    assert installments_due(date.fromisoformat(first), total, date.fromisoformat(today)) == expected


def test_installment_dates_are_clamped_to_the_end_of_the_month() -> None:
    first = date(2026, 1, 31)
    assert [installment_due_on(first, number).isoformat() for number in range(1, 5)] == [
        "2026-01-31",
        "2026-02-28",
        "2026-03-31",
        "2026-04-30",
    ]
    assert installment_due_on(date(2027, 12, 31), 3) == date(2028, 2, 29)


def test_the_summary_compares_installments_with_income(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    for day, amount in (("2026-08-15", "4000000"), ("2026-09-15", "5000000")):
        create_transaction(
            client,
            user_headers,
            kind="income",
            account_id=ids["bank"],
            category_id=ids["salary"],
            amount=amount,
            occurred_on=day,
        )
    # October has income too; November (the current month) does not count.
    for day in ("2026-10-15", "2026-11-15"):
        create_transaction(
            client,
            user_headers,
            kind="income",
            account_id=ids["bank"],
            category_id=ids["salary"],
            amount="6000000",
            occurred_on=day,
        )
    _create(client, user_headers, _vehicle_loan(ids))
    _create(
        client,
        user_headers,
        _vehicle_loan(
            ids,
            name="Libre inversión",
            installment_amount="300000",
            installments_total=12,
            first_due_on="2025-01-10",
            category_id=ids["personal"],
        ),
    )

    summary = _list(client, user_headers)

    # The second loan finished in December 2025: it no longer counts per month.
    assert summary["loans"][1]["remaining"] == 0
    assert summary["loans"][1]["next_installment"] is None
    assert (summary["currency"], summary["monthly_total"], summary["average_income"]) == (
        "COP",
        "1200000",
        "5000000",
    )
    assert summary["income_percent"] == 24


def test_without_income_there_is_no_percentage(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    _create(client, user_headers, _vehicle_loan(ids))

    summary = _list(client, user_headers)

    assert (summary["average_income"], summary["income_percent"]) == (None, None)


def test_loans_can_be_changed_archived_and_deleted(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    loan = _create(client, user_headers, _vehicle_loan(ids)).json()

    changed = client.patch(
        f"/v1/loans/{loan['id']}",
        json={"installment_amount": "1250000", "account_id": None},
        headers=user_headers,
    )
    archived = client.post(f"/v1/loans/{loan['id']}/archive", headers=user_headers)
    # The category is free again once the loan is archived.
    again = _create(client, user_headers, _vehicle_loan(ids, name="Nuevo vehículo"))

    assert changed.status_code == 200, changed.text
    assert (changed.json()["installment_amount"], changed.json()["account_id"]) == (
        "1250000",
        None,
    )
    assert changed.json()["pending_amount"] == "41250000"
    assert archived.json()["is_archived"] is True
    assert again.status_code == 201, again.text
    assert [item["name"] for item in _list(client, user_headers)["loans"]] == ["Nuevo vehículo"]
    assert len(_list(client, user_headers, include_archived=True)["loans"]) == 2
    assert client.delete(f"/v1/loans/{loan['id']}", headers=user_headers).status_code == 204
    assert client.delete(f"/v1/loans/{loan['id']}", headers=user_headers).status_code == 404


@pytest.mark.parametrize(
    ("fields", "status"),
    [
        ({"category": "loans"}, 422),
        ({"category": "salary"}, 422),
        ({"category": None}, 404),
        ({"installments_total": 0}, 422),
        ({"installments_total": 601}, 422),
        ({"installment_amount": "0"}, 422),
        ({"name": ""}, 422),
        ({"account_id": 999_999}, 404),
        ({"interest_rate": "1.5"}, 422),
    ],
)
def test_invalid_loans_are_rejected(
    client: TestClient,
    user_headers: dict[str, str],
    ids: dict[str, int],
    fields: dict[str, Any],
    status: int,
) -> None:
    if "category" in fields:
        name = fields.pop("category")
        fields["category_id"] = ids[name] if name else 999_999

    response = _create(client, user_headers, _vehicle_loan(ids, **fields))

    assert response.status_code == status, response.text


def test_a_category_has_one_active_loan(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    _create(client, user_headers, _vehicle_loan(ids))
    other = _create(client, user_headers, _vehicle_loan(ids, category_id=ids["personal"])).json()

    second = _create(client, user_headers, _vehicle_loan(ids))
    moved = client.patch(
        f"/v1/loans/{other['id']}", json={"category_id": ids["vehicle"]}, headers=user_headers
    )

    assert second.status_code == 409, second.text
    assert moved.status_code == 409, moved.text


def test_loans_keep_categories_and_accounts_from_being_deleted(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    payer = create_account(client, user_headers, name="Pagadora")["id"]
    _create(client, user_headers, _vehicle_loan(ids, account_id=payer))

    category = client.delete(f"/v1/categories/{ids['vehicle']}", headers=user_headers)
    account = client.delete(f"/v1/accounts/{payer}", headers=user_headers)

    assert category.status_code == 409, category.text
    assert account.status_code == 409, account.text
    assert "loan" in account.json()["error"]["message"]


def test_merging_categories_moves_the_loan(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    loan = _create(client, user_headers, _vehicle_loan(ids)).json()

    merged = client.post(
        f"/v1/categories/{ids['vehicle']}/merge",
        json={"target_id": ids["personal"]},
        headers=user_headers,
    )

    assert merged.status_code == 200, merged.text
    assert [(item["id"], item["category_id"]) for item in _list(client, user_headers)["loans"]] == [
        (loan["id"], ids["personal"])
    ]
    taken = _create(client, user_headers, _vehicle_loan(ids, category_id=ids["personal"]))
    assert taken.status_code == 409


def test_loans_scopes_and_isolation(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int], create_user: UserFactory
) -> None:
    loan = _create(client, user_headers, _vehicle_loan(ids)).json()
    created = client.post(
        "/v1/api-keys",
        json={"name": "Key", "scopes": ["reports:read", "transactions:write"]},
        headers=user_headers,
    )
    key = bearer(created.json()["key"])

    assert client.get("/v1/loans", headers=key).status_code == 200
    assert _create(client, key, _vehicle_loan(ids)).status_code == 403
    assert client.post(f"/v1/loans/{loan['id']}/archive", headers=key).status_code == 403

    create_user("other@example.com")
    other = auth_headers(client, "other@example.com")
    assert client.get("/v1/loans", headers=other).json()["loans"] == []
    assert client.patch(f"/v1/loans/{loan['id']}", json={}, headers=other).status_code == 404
    assert _create(client, other, _vehicle_loan(ids)).status_code == 404
