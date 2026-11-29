from datetime import UTC, date, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.recurrences.domain import Frequency, Schedule
from app.transactions.infrastructure import TransactionModel
from tests.support import (
    FrozenClock,
    UserFactory,
    auth_headers,
    bearer,
    category_id,
    create_account,
    create_transaction,
)

# Today is Monday 2026-11-30 in Bogotá.
TODAY = datetime(2026, 11, 30, 17, 0, tzinfo=UTC)


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(TODAY)


@pytest.fixture
def ids(client: TestClient, user_headers: dict[str, str]) -> dict[str, int]:
    def find(group: str, child: str | None = None) -> int:
        return category_id(client, user_headers, group, child)

    return {
        "bank": create_account(client, user_headers, name="Banco A", opening_balance="1000000")[
            "id"
        ],
        "fund": create_account(client, user_headers, name="Fondo de arriendo", type="fund")["id"],
        "salary": find("Ingresos", "Salario"),
        "rent": find("Vivienda", "Arriendo"),
        "utilities": find("Vivienda", "Servicios públicos"),
        "music": find("Entretenimiento", "Suscripciones"),
    }


def _salary(ids: dict[str, int], **fields: Any) -> dict[str, Any]:
    return {
        "name": "Salario",
        "kind": "income",
        "amount": "2500000",
        "account_id": ids["bank"],
        "category_id": ids["salary"],
        "frequency": "semimonthly",
        "days_of_month": [15, 31],
        "anchor_on": "2026-11-01",
        **fields,
    }


def _create(client: TestClient, headers: dict[str, str], payload: dict[str, Any]) -> Any:
    return client.post("/v1/recurrences", json=payload, headers=headers)


def _template(client: TestClient, headers: dict[str, str], payload: dict[str, Any]) -> dict:
    response = _create(client, headers, payload)
    assert response.status_code == 201, response.text
    return response.json()


def _confirm(
    client: TestClient,
    headers: dict[str, str],
    recurrence: int,
    due_on: str,
    body: dict[str, Any] | None = None,
) -> Any:
    return client.post(
        f"/v1/recurrences/{recurrence}/occurrences/{due_on}/confirm", json=body, headers=headers
    )


def _transaction_count(app: FastAPI) -> int:
    with app.state.session_factory() as session:
        return session.scalar(select(func.count()).select_from(TransactionModel)) or 0


# --- Schedules ----------------------------------------------------------------------------


def _dates(schedule: Schedule, start: str, end: str) -> list[str]:
    days = schedule.dates_between(date.fromisoformat(start), date.fromisoformat(end))
    return [day.isoformat() for day in days]


def test_weekly_and_biweekly_schedules_follow_the_anchor_weekday() -> None:
    weekly = Schedule(Frequency.WEEKLY, date(2026, 11, 2), None)
    biweekly = Schedule(Frequency.BIWEEKLY, date(2026, 11, 2), date(2026, 12, 14))

    assert _dates(weekly, "2026-11-01", "2026-11-23") == [
        "2026-11-02",
        "2026-11-09",
        "2026-11-16",
        "2026-11-23",
    ]
    assert _dates(weekly, "2026-11-10", "2026-11-16") == ["2026-11-16"]
    assert _dates(biweekly, "2026-11-03", "2027-01-31") == [
        "2026-11-16",
        "2026-11-30",
        "2026-12-14",
    ]


def test_monthly_schedules_clamp_to_the_end_of_the_month() -> None:
    monthly = Schedule(Frequency.MONTHLY, date(2026, 1, 31), None, (31,))
    semimonthly = Schedule(Frequency.SEMIMONTHLY, date(2026, 11, 1), None, (15, 31))
    late = Schedule(Frequency.SEMIMONTHLY, date(2027, 2, 1), None, (29, 30))

    assert _dates(monthly, "2026-01-01", "2026-04-30") == [
        "2026-01-31",
        "2026-02-28",
        "2026-03-31",
        "2026-04-30",
    ]
    assert _dates(semimonthly, "2026-11-01", "2026-12-31") == [
        "2026-11-15",
        "2026-11-30",
        "2026-12-15",
        "2026-12-31",
    ]
    # Both days fall on 28 Feb: a single occurrence.
    assert _dates(late, "2027-02-01", "2027-03-31") == ["2027-02-28", "2027-03-29", "2027-03-30"]


def test_yearly_schedules_and_their_limits() -> None:
    yearly = Schedule(Frequency.YEARLY, date(2028, 2, 29), date(2031, 1, 1))
    monthly = Schedule(Frequency.MONTHLY, date(2026, 11, 20), date(2027, 1, 19), (20,))

    assert _dates(yearly, "2027-01-01", "2032-12-31") == ["2028-02-29", "2029-02-28", "2030-02-28"]
    # Never before the anchor nor after the end.
    assert _dates(monthly, "2026-10-01", "2027-06-30") == ["2026-11-20", "2026-12-20"]
    assert monthly.occurs_on(date(2026, 12, 20))
    assert not monthly.occurs_on(date(2026, 12, 21))


# --- Templates ----------------------------------------------------------------------------


def test_creating_a_template_writes_nothing_to_the_ledger(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int], app: FastAPI
) -> None:
    before = _transaction_count(app)

    created = _template(client, user_headers, _salary(ids))

    assert created == {
        "id": created["id"],
        "name": "Salario",
        "kind": "income",
        "amount": "2500000",
        "currency": "COP",
        "is_estimate": False,
        "account_id": ids["bank"],
        "to_account_id": None,
        "category_id": ids["salary"],
        "description": None,
        "payee": None,
        "frequency": "semimonthly",
        "anchor_on": "2026-11-01",
        "ends_on": None,
        "days_of_month": [15, 31],
        "loan_id": None,
        "is_active": True,
        "next_due_on": "2026-11-30",
    }
    assert _transaction_count(app) == before
    assert client.get("/v1/recurrences", headers=user_headers).json() == [created]


def test_templates_can_be_changed_and_deleted_keeping_their_movements(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int], app: FastAPI
) -> None:
    template = _template(client, user_headers, _salary(ids))
    _confirm(client, user_headers, template["id"], "2026-11-15")

    changed = client.patch(
        f"/v1/recurrences/{template['id']}",
        json={"amount": "2600000", "is_estimate": True, "is_active": False},
        headers=user_headers,
    )
    deleted = client.delete(f"/v1/recurrences/{template['id']}", headers=user_headers)

    assert changed.status_code == 200, changed.text
    assert (changed.json()["amount"], changed.json()["is_estimate"]) == ("2600000", True)
    assert changed.json()["is_active"] is False
    assert deleted.status_code == 204
    assert client.get("/v1/recurrences", headers=user_headers).json() == []
    # The opening balance and the confirmed salary stay.
    assert _transaction_count(app) == 2


def test_monthly_templates_default_to_the_anchor_day(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    payload = _salary(ids, frequency="monthly", days_of_month=[], anchor_on="2026-12-03")

    created = _template(client, user_headers, payload)

    assert (created["days_of_month"], created["next_due_on"]) == ([3], "2026-12-03")


@pytest.mark.parametrize(
    ("fields", "status"),
    [
        ({"category": "rent"}, 422),
        ({"kind": "transfer"}, 422),
        ({"kind": "transfer", "category_id": None}, 422),
        ({"kind": "expense", "category": "rent", "to_account": "fund"}, 422),
        ({"frequency": "semimonthly", "days_of_month": [15]}, 422),
        ({"frequency": "weekly", "days_of_month": [15]}, 422),
        ({"frequency": "monthly", "days_of_month": [32]}, 422),
        ({"ends_on": "2026-10-31"}, 422),
        ({"amount": "0"}, 422),
        ({"name": ""}, 422),
        ({"frequency": "daily"}, 422),
        ({"color": "red"}, 422),
        ({"account_id": 999_999}, 404),
        ({"category_id": 999_999}, 404),
        ({"loan_id": 999_999}, 404),
    ],
)
def test_invalid_templates_are_rejected(
    client: TestClient,
    user_headers: dict[str, str],
    ids: dict[str, int],
    fields: dict[str, Any],
    status: int,
) -> None:
    if "category" in fields:
        fields["category_id"] = ids[fields.pop("category")]
    if "to_account" in fields:
        fields["to_account_id"] = ids[fields.pop("to_account")]

    response = _create(client, user_headers, _salary(ids, **fields))

    assert response.status_code == status, response.text


def test_a_loan_has_one_expense_template(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    vehicle = category_id(client, user_headers, "Créditos", "Vehículo")
    loan = client.post(
        "/v1/loans",
        json={
            "name": "Crédito vehículo",
            "installment_amount": "1200000",
            "installments_total": 60,
            "first_due_on": "2024-09-05",
            "category_id": vehicle,
        },
        headers=user_headers,
    ).json()
    installment = {
        "name": "Cuota vehículo",
        "kind": "expense",
        "amount": "1200000",
        "account_id": ids["bank"],
        "category_id": vehicle,
        "frequency": "monthly",
        "days_of_month": [5],
        "anchor_on": "2026-12-05",
        "loan_id": loan["id"],
    }

    first = _create(client, user_headers, installment)
    second = _create(client, user_headers, installment)
    income = _create(client, user_headers, _salary(ids, loan_id=loan["id"]))

    assert first.status_code == 201, first.text
    assert first.json()["loan_id"] == loan["id"]
    assert second.status_code == 409, second.text
    assert income.status_code == 422, income.text
    # Deleting the loan keeps the template.
    assert client.delete(f"/v1/loans/{loan['id']}", headers=user_headers).status_code == 204
    assert client.get("/v1/recurrences", headers=user_headers).json()[0]["loan_id"] is None


# --- Occurrences --------------------------------------------------------------------------


def test_recetario_4_6_semimonthly_salary(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int], app: FastAPI
) -> None:
    # Step 1.
    template = _template(client, user_headers, _salary(ids))
    assert _transaction_count(app) == 1  # the opening balance only

    # Step 2: the 15th was a Sunday and the pay arrived on Friday the 13th.
    confirmed = _confirm(
        client, user_headers, template["id"], "2026-11-15", {"occurred_on": "2026-11-13"}
    )
    assert confirmed.status_code == 201, confirmed.text
    body = confirmed.json()
    assert (body["recurrence_id"], body["due_on"], body["status"]) == (
        template["id"],
        "2026-11-15",
        "confirmed",
    )
    movement = body["transaction"]
    assert body["transaction_id"] == movement["id"]
    assert movement["kind"] == "income"
    assert (movement["occurred_on"], movement["description"]) == ("2026-11-13", "Salario")
    assert (movement["source"], movement["source_ref"]) == (
        "recurrence",
        f"{template['id']}:2026-11-15",
    )
    assert movement["entries"][0]["amount"] == "2500000"
    assert movement["category_id"] == ids["salary"]

    # Step 3: the 30th was already recorded (e.g. with Siri): "Es este" links it.
    recorded = create_transaction(
        client,
        user_headers,
        kind="income",
        account_id=ids["bank"],
        category_id=ids["salary"],
        amount="2500000",
        description="Pago nómina",
        occurred_on="2026-11-30",
    )
    count = _transaction_count(app)
    linked = _confirm(
        client, user_headers, template["id"], "2026-11-30", {"transaction_id": recorded["id"]}
    )
    assert linked.status_code == 201, linked.text
    assert linked.json()["transaction"]["source"] == "manual"
    assert _transaction_count(app) == count

    # Step 4: deleting that movement makes the occurrence pending again.
    client.delete(f"/v1/transactions/{recorded['id']}", headers=user_headers)
    again = _confirm(client, user_headers, template["id"], "2026-11-30")
    assert again.status_code == 201, again.text


def test_confirming_twice_is_a_conflict(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int], app: FastAPI
) -> None:
    template = _template(client, user_headers, _salary(ids))
    first = _confirm(client, user_headers, template["id"], "2026-11-15")
    count = _transaction_count(app)

    second = _confirm(client, user_headers, template["id"], "2026-11-15")

    assert first.status_code == 201
    assert second.status_code == 409, second.text
    assert _transaction_count(app) == count


def test_skipping_can_be_undone(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    template = _template(client, user_headers, _salary(ids))
    url = f"/v1/recurrences/{template['id']}/occurrences/2026-11-15"

    skipped = client.post(f"{url}/skip", headers=user_headers)
    blocked = _confirm(client, user_headers, template["id"], "2026-11-15")
    undone = client.delete(url, headers=user_headers)
    missing = client.delete(url, headers=user_headers)
    confirmed = _confirm(client, user_headers, template["id"], "2026-11-15")

    assert skipped.status_code == 201, skipped.text
    assert skipped.json() == {
        "recurrence_id": template["id"],
        "due_on": "2026-11-15",
        "status": "skipped",
        "transaction_id": None,
    }
    assert blocked.status_code == 409
    assert undone.status_code == 204
    assert missing.status_code == 404
    assert confirmed.status_code == 201


def test_undoing_a_confirmation_keeps_its_movement(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int], app: FastAPI
) -> None:
    template = _template(client, user_headers, _salary(ids))
    confirmed = _confirm(client, user_headers, template["id"], "2026-11-15").json()

    undone = client.delete(
        f"/v1/recurrences/{template['id']}/occurrences/2026-11-15", headers=user_headers
    )

    assert undone.status_code == 204
    assert client.get(
        f"/v1/transactions/{confirmed['transaction_id']}", headers=user_headers
    ).is_success


def test_only_scheduled_dates_are_occurrences(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    template = _template(client, user_headers, _salary(ids))

    response = _confirm(client, user_headers, template["id"], "2026-11-14")
    skip = client.post(
        f"/v1/recurrences/{template['id']}/occurrences/2026-10-15/skip", headers=user_headers
    )

    assert response.status_code == 404, response.text
    assert skip.status_code == 404


def test_confirming_with_changes(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    template = _template(
        client,
        user_headers,
        {
            "name": "Servicios",
            "kind": "expense",
            "amount": "300000",
            "is_estimate": True,
            "account_id": ids["bank"],
            "category_id": ids["utilities"],
            "description": "Servicios públicos",
            "payee": "Empresa de servicios",
            "frequency": "monthly",
            "anchor_on": "2026-11-20",
        },
    )

    response = _confirm(
        client,
        user_headers,
        template["id"],
        "2026-11-20",
        {"amount": "287450.50", "notes": "Factura de noviembre"},
    )

    movement = response.json()["transaction"]
    assert movement["entries"][0]["amount"] == "-287450.50"
    assert (movement["description"], movement["payee"], movement["notes"]) == (
        "Servicios públicos",
        "Empresa de servicios",
        "Factura de noviembre",
    )
    assert movement["occurred_on"] == "2026-11-20"


def test_transfer_templates_create_transfers(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    template = _template(
        client,
        user_headers,
        {
            "name": "Aporte arriendo",
            "kind": "transfer",
            "amount": "1000000",
            "account_id": ids["bank"],
            "to_account_id": ids["fund"],
            "frequency": "semimonthly",
            "days_of_month": [15, 31],
            "anchor_on": "2026-11-01",
        },
    )

    movement = _confirm(client, user_headers, template["id"], "2026-11-30").json()["transaction"]

    assert movement["kind"] == "transfer"
    assert [(entry["account_id"], entry["amount"]) for entry in movement["entries"]] == [
        (ids["bank"], "-1000000"),
        (ids["fund"], "1000000"),
    ]


def test_invalid_links_are_rejected(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int], create_user: UserFactory
) -> None:
    template = _template(client, user_headers, _salary(ids))
    expense = create_transaction(
        client,
        user_headers,
        kind="expense",
        account_id=ids["bank"],
        category_id=ids["rent"],
        amount="10",
        occurred_on="2026-11-15",
    )
    income = create_transaction(
        client,
        user_headers,
        kind="income",
        account_id=ids["bank"],
        category_id=ids["salary"],
        amount="10",
        occurred_on="2026-11-15",
    )
    _confirm(client, user_headers, template["id"], "2026-11-15", {"transaction_id": income["id"]})
    create_user("other@example.com")
    other = auth_headers(client, "other@example.com")
    foreign = create_transaction(
        client,
        other,
        kind="adjustment",
        account_id=create_account(client, other)["id"],
        amount="10",
    )

    kind = _confirm(
        client, user_headers, template["id"], "2026-11-30", {"transaction_id": expense["id"]}
    )
    taken = _confirm(
        client, user_headers, template["id"], "2026-11-30", {"transaction_id": income["id"]}
    )
    stranger = _confirm(
        client, user_headers, template["id"], "2026-11-30", {"transaction_id": foreign["id"]}
    )
    both = _confirm(
        client,
        user_headers,
        template["id"],
        "2026-11-30",
        {"transaction_id": expense["id"], "amount": "5"},
    )

    assert kind.status_code == 422, kind.text
    assert taken.status_code == 409, taken.text
    assert stranger.status_code == 404, stranger.text
    assert both.status_code == 422, both.text


def test_templates_keep_accounts_and_categories_from_being_deleted(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    payer = create_account(client, user_headers, name="Pagadora")["id"]
    gifts = category_id(client, user_headers, "Regalos y donaciones")
    _template(
        client,
        user_headers,
        _salary(
            ids,
            kind="expense",
            account_id=payer,
            category_id=gifts,
            frequency="monthly",
            days_of_month=[1],
        ),
    )

    account = client.delete(f"/v1/accounts/{payer}", headers=user_headers)
    category = client.delete(f"/v1/categories/{gifts}", headers=user_headers)

    assert account.status_code == 409, account.text
    assert category.status_code == 409, category.text
    assert "recurrence" in category.json()["error"]["message"]


def test_merging_categories_moves_templates(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    template = _template(
        client,
        user_headers,
        _salary(
            ids,
            kind="expense",
            category_id=ids["utilities"],
            frequency="monthly",
            days_of_month=[1],
        ),
    )

    merged = client.post(
        f"/v1/categories/{ids['utilities']}/merge",
        json={"target_id": ids["rent"]},
        headers=user_headers,
    )

    assert merged.status_code == 200, merged.text
    assert (
        client.get("/v1/recurrences", headers=user_headers).json()[0]["category_id"] == ids["rent"]
    )
    assert _confirm(client, user_headers, template["id"], "2026-11-01").status_code == 201


def test_recurrence_scopes_and_isolation(
    client: TestClient,
    user_headers: dict[str, str],
    ids: dict[str, int],
    create_user: UserFactory,
) -> None:
    template = _template(client, user_headers, _salary(ids))

    def key(*scopes: str) -> dict[str, str]:
        created = client.post(
            "/v1/api-keys", json={"name": "Key", "scopes": list(scopes)}, headers=user_headers
        )
        return bearer(created.json()["key"])

    writer, reader = key("transactions:write"), key("reports:read")
    assert client.get("/v1/recurrences", headers=reader).status_code == 200
    assert client.get("/v1/recurrences", headers=writer).status_code == 403
    assert _create(client, writer, _salary(ids)).status_code == 403
    assert client.delete(f"/v1/recurrences/{template['id']}", headers=writer).status_code == 403
    assert _confirm(client, reader, template["id"], "2026-11-15").status_code == 403
    confirmed = _confirm(client, writer, template["id"], "2026-11-15")
    assert confirmed.status_code == 201, confirmed.text
    # Confirmed occurrences record `recurrence`, also with an API key.
    assert confirmed.json()["transaction"]["source"] == "recurrence"
    skip = client.post(
        f"/v1/recurrences/{template['id']}/occurrences/2026-11-30/skip", headers=writer
    )
    assert skip.status_code == 201

    create_user("other@example.com")
    other = auth_headers(client, "other@example.com")
    assert client.get("/v1/recurrences", headers=other).json() == []
    assert _confirm(client, other, template["id"], "2026-12-15").status_code == 404
    assert client.patch(
        f"/v1/recurrences/{template['id']}", json={"name": "x"}, headers=other
    ).status_code == (404)
