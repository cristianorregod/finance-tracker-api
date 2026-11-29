from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.recurrences.domain import (
    Frequency,
    MatchCandidate,
    PendingOccurrence,
    Recurrence,
    RecurrenceKind,
    RecurrenceValues,
    Schedule,
    find_matches,
)
from app.transactions.infrastructure import TransactionModel
from tests.support import (
    FrozenClock,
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
        "bank": create_account(client, user_headers, name="Banco A", opening_balance="9000000")[
            "id"
        ],
        "salary": find("Ingresos", "Salario"),
        "rent": find("Vivienda", "Arriendo"),
        "music": find("Entretenimiento", "Suscripciones"),
        "groceries": find("Alimentación", "Mercado"),
        "vehicle": find("Créditos", "Vehículo"),
    }


def _template(client: TestClient, headers: dict[str, str], **fields: Any) -> dict[str, Any]:
    response = client.post("/v1/recurrences", json=fields, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def _salary(client: TestClient, headers: dict[str, str], ids: dict[str, int]) -> dict:
    return _template(
        client,
        headers,
        name="Salario",
        kind="income",
        amount="2500000",
        account_id=ids["bank"],
        category_id=ids["salary"],
        frequency="semimonthly",
        days_of_month=[15, 31],
        anchor_on="2026-11-01",
    )


def _income(
    client: TestClient, headers: dict[str, str], ids: dict[str, int], day: str, **fields: Any
) -> dict[str, Any]:
    return create_transaction(
        client,
        headers,
        kind="income",
        account_id=ids["bank"],
        category_id=ids["salary"],
        amount="2500000",
        occurred_on=day,
        **fields,
    )


def _upcoming(client: TestClient, headers: dict[str, str], **params: Any) -> dict[str, Any]:
    response = client.get("/v1/reports/upcoming", params=params, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _summary(report: dict[str, Any]) -> list[tuple[str, str, bool]]:
    return [(item["type"], item["due_on"], item["overdue"]) for item in report["items"]]


def _transaction_count(app: FastAPI) -> int:
    with app.state.session_factory() as session:
        return session.scalar(select(func.count()).select_from(TransactionModel)) or 0


def test_recetario_4_6_matches_link_without_duplicating(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int], app: FastAPI
) -> None:
    template = _salary(client, user_headers, ids)
    client.post(
        f"/v1/recurrences/{template['id']}/occurrences/2026-11-15/confirm",
        json={"occurred_on": "2026-11-13"},
        headers=user_headers,
    )
    # Already recorded with Siri on the 30th.
    recorded = _income(client, user_headers, ids, "2026-11-30", description="Nómina")
    count = _transaction_count(app)

    report = _upcoming(client, user_headers)

    assert (report["on"], report["from"], report["to"]) == (
        "2026-11-30",
        "2026-10-01",
        "2026-12-30",
    )
    # The 15th is confirmed: only the 30th and 15 Dec are pending.
    assert _summary(report) == [
        ("recurrence", "2026-11-30", False),
        ("recurrence", "2026-12-15", False),
    ]
    first = report["items"][0]
    assert first == {
        "type": "recurrence",
        "due_on": "2026-11-30",
        "overdue": False,
        "name": "Salario",
        "amount": "2500000",
        "currency": "COP",
        "is_estimate": False,
        "account_id": ids["bank"],
        "recurrence_id": template["id"],
        "kind": "income",
        "to_account_id": None,
        "category_id": ids["salary"],
        "loan_id": None,
        "installment": None,
        "match": {
            "transaction_id": recorded["id"],
            "occurred_on": "2026-11-30",
            "amount": "2500000",
            "description": "Nómina",
        },
        "statement_on": None,
    }
    assert report["items"][1]["match"] is None
    # Reading upcoming payments writes nothing.
    assert _transaction_count(app) == count

    # "Es este".
    linked = client.post(
        f"/v1/recurrences/{template['id']}/occurrences/2026-11-30/confirm",
        json={"transaction_id": first["match"]["transaction_id"]},
        headers=user_headers,
    )
    assert linked.status_code == 201, linked.text
    assert _transaction_count(app) == count
    assert _summary(_upcoming(client, user_headers)) == [("recurrence", "2026-12-15", False)]

    # Deleting the movement makes the occurrence pending again.
    client.delete(f"/v1/transactions/{recorded['id']}", headers=user_headers)
    again = _upcoming(client, user_headers)
    assert _summary(again)[0] == ("recurrence", "2026-11-30", False)
    assert again["items"][0]["match"] is None


def test_overdue_occurrences_come_first_within_sixty_days(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    rent = _template(
        client,
        user_headers,
        name="Arriendo",
        kind="expense",
        amount="2000000",
        account_id=ids["bank"],
        category_id=ids["rent"],
        frequency="monthly",
        days_of_month=[10],
        anchor_on="2026-08-01",
    )
    _template(
        client,
        user_headers,
        name="Música",
        kind="expense",
        amount="17900",
        is_estimate=True,
        account_id=ids["bank"],
        category_id=ids["music"],
        frequency="monthly",
        days_of_month=[3],
        anchor_on="2026-12-01",
        is_active=False,
    )
    client.post(f"/v1/recurrences/{rent['id']}/occurrences/2026-11-10/skip", headers=user_headers)

    report = _upcoming(client, user_headers, days=15)

    # 10 Aug and 10 Sep are more than 60 days ago; November is skipped; inactive templates
    # never show.
    assert _summary(report) == [
        ("recurrence", "2026-10-10", True),
        ("recurrence", "2026-12-10", False),
    ]
    assert report["to"] == "2026-12-15"


def test_card_payments_show_their_estimated_statement(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    visa = create_account(
        client,
        user_headers,
        name="Tarjeta Visa",
        type="credit_card",
        credit_limit="10000000",
        statement_day=20,
        payment_due_day=5,
    )["id"]
    paid = create_account(
        client,
        user_headers,
        name="Tarjeta pagada",
        type="credit_card",
        credit_limit="10000000",
        statement_day=20,
        payment_due_day=5,
    )["id"]
    create_account(client, user_headers, name="Sin corte", type="credit_card")
    for card in (visa, paid):
        create_transaction(
            client,
            user_headers,
            kind="expense",
            account_id=card,
            category_id=ids["groceries"],
            amount="1800000",
            occurred_on="2026-11-10",
        )
    create_transaction(
        client,
        user_headers,
        kind="transfer",
        from_account_id=ids["bank"],
        to_account_id=visa,
        amount="500000",
        occurred_on="2026-11-25",
    )
    create_transaction(
        client,
        user_headers,
        kind="transfer",
        from_account_id=ids["bank"],
        to_account_id=paid,
        amount="1800000",
        occurred_on="2026-11-25",
    )

    report = _upcoming(client, user_headers)

    assert report["items"] == [
        {
            "type": "card_payment",
            "due_on": "2026-12-05",
            "overdue": False,
            "name": "Tarjeta Visa",
            "amount": "1300000",
            "currency": "COP",
            "is_estimate": True,
            "account_id": visa,
            "recurrence_id": None,
            "kind": None,
            "to_account_id": None,
            "category_id": None,
            "loan_id": None,
            "installment": None,
            "match": None,
            "statement_on": "2026-11-20",
        }
    ]


def test_recetario_4_5_loan_installments_in_upcoming_payments(
    client: TestClient,
    user_headers: dict[str, str],
    ids: dict[str, int],
    clock: FrozenClock,
) -> None:
    # Step 1: "Agregar a próximos pagos".
    created = client.post(
        "/v1/loans",
        json={
            "name": "Crédito vehículo",
            "installment_amount": "1200000",
            "installments_total": 60,
            "first_due_on": "2024-09-05",
            "category_id": ids["vehicle"],
            "account_id": ids["bank"],
            "add_to_upcoming": True,
        },
        headers=user_headers,
    )
    assert created.status_code == 201, created.text
    loan = created.json()
    template = client.get("/v1/recurrences", headers=user_headers).json()[0]
    assert loan["recurrence_id"] == template["id"]
    assert (template["kind"], template["frequency"], template["days_of_month"]) == (
        "expense",
        "monthly",
        [5],
    )
    assert (template["anchor_on"], template["ends_on"], template["loan_id"]) == (
        "2026-12-05",
        "2029-08-05",
        loan["id"],
    )

    # Step 3: 5 Dec, "Cuota 28 de 60 · 1.200.000" → Registrar.
    clock.advance(timedelta(days=5))
    headers = auth_headers(client, "user@example.com")
    item = _upcoming(client, headers)["items"][0]
    assert (item["due_on"], item["name"], item["amount"]) == (
        "2026-12-05",
        "Crédito vehículo",
        "1200000",
    )
    assert item["installment"] == {"number": 28, "total": 60}
    confirmed = client.post(
        f"/v1/recurrences/{template['id']}/occurrences/2026-12-05/confirm", headers=headers
    )
    movement = confirmed.json()["transaction"]
    assert (movement["kind"], movement["category_id"], movement["source"]) == (
        "expense",
        ids["vehicle"],
        "recurrence",
    )
    assert movement["entries"] == [
        {
            "account_id": ids["bank"],
            "currency": "COP",
            "amount": "-1200000",
            "amount_base": "-1200000",
        }
    ]
    card = client.get("/v1/loans", headers=headers).json()["loans"][0]
    assert card["last_due"] == {"number": 28, "due_on": "2026-12-05", "registered": True}


def test_a_loan_without_account_cannot_be_added_to_upcoming_payments(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    response = client.post(
        "/v1/loans",
        json={
            "name": "Crédito vehículo",
            "installment_amount": "1200000",
            "installments_total": 60,
            "first_due_on": "2024-09-05",
            "category_id": ids["vehicle"],
            "add_to_upcoming": True,
        },
        headers=user_headers,
    )

    assert response.status_code == 422, response.text
    # Nothing was created.
    assert client.get("/v1/loans", headers=user_headers).json()["loans"] == []


def _recurrence(recurrence_id: int, **fields: Any) -> Recurrence:
    values = {
        "name": "Salario",
        "kind": RecurrenceKind.INCOME,
        "amount": 100,
        "is_estimate": False,
        "account_id": 1,
        "to_account_id": None,
        "category_id": 7,
        "description": None,
        "payee": None,
        "schedule": Schedule(Frequency.WEEKLY, date(2026, 11, 2), None),
        "loan_id": None,
        "is_active": True,
        **fields,
    }
    return Recurrence(
        id=recurrence_id,
        user_id=1,
        values=RecurrenceValues(**values),
        created_at=TODAY,
        updated_at=TODAY,
    )


def _candidate(transaction_id: int, day: str, **fields: Any) -> MatchCandidate:
    values = {
        "kind": "income",
        "account_id": 1,
        "to_account_id": None,
        "category_id": 7,
        "amount": 100,
        "description": "x",
        **fields,
    }
    return MatchCandidate(
        transaction_id=transaction_id, occurred_on=date.fromisoformat(day), **values
    )


def test_matches_need_the_same_kind_account_and_category_within_three_days() -> None:
    recurrence = _recurrence(1)
    pending = [
        PendingOccurrence(recurrence, date(2026, 11, 9)),
        PendingOccurrence(recurrence, date(2026, 11, 16)),
        PendingOccurrence(recurrence, date(2026, 11, 23)),
    ]
    candidates = [
        # 9 Nov: two candidates, the closest wins.
        _candidate(10, "2026-11-12"),
        _candidate(11, "2026-11-08"),
        # 16 Nov: another account, category or kind never matches, and 12 Nov is four days
        # away.
        _candidate(12, "2026-11-16", account_id=2),
        _candidate(13, "2026-11-16", category_id=8),
        _candidate(14, "2026-11-16", kind="expense"),
        # 23 Nov: four days away.
        _candidate(15, "2026-11-27"),
    ]

    matches = find_matches(pending, candidates)

    assert {due.isoformat(): match.transaction_id for (_, due), match in matches.items()} == {
        "2026-11-09": 11,
    }


def test_a_transaction_matches_one_occurrence_only() -> None:
    recurrence = _recurrence(1)
    pending = [
        PendingOccurrence(recurrence, date(2026, 11, 9)),
        PendingOccurrence(recurrence, date(2026, 11, 16)),
    ]

    matches = find_matches(pending, [_candidate(20, "2026-11-12")])

    assert [(due.isoformat(), match.transaction_id) for (_, due), match in matches.items()] == [
        ("2026-11-09", 20)
    ]


def test_transfer_matches_need_both_accounts() -> None:
    transfer = _recurrence(
        1, kind=RecurrenceKind.TRANSFER, account_id=1, to_account_id=2, category_id=None
    )
    pending = [PendingOccurrence(transfer, date(2026, 11, 15))]
    candidates = [
        _candidate(30, "2026-11-15", kind="transfer", to_account_id=3, category_id=None),
        _candidate(31, "2026-11-16", kind="transfer", to_account_id=2, category_id=None),
    ]

    matches = find_matches(pending, candidates)

    assert [match.transaction_id for match in matches.values()] == [31]


def test_upcoming_needs_reports_read_and_a_sensible_range(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    def key(*scopes: str) -> dict[str, str]:
        created = client.post(
            "/v1/api-keys", json={"name": "Key", "scopes": list(scopes)}, headers=user_headers
        )
        return bearer(created.json()["key"])

    assert client.get("/v1/reports/upcoming", headers=key("reports:read")).status_code == 200
    assert client.get("/v1/reports/upcoming", headers=key("transactions:write")).status_code == (
        403
    )
    for days in (0, 93):
        response = client.get("/v1/reports/upcoming", params={"days": days}, headers=user_headers)
        assert response.status_code == 422
