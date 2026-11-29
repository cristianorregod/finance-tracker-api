from datetime import UTC, date, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.accounts.domain import last_statement_on, payment_due_after
from tests.support import FrozenClock, bearer, category_id, create_account, create_transaction

# Today is Sunday 2026-11-29 in Bogotá.
TODAY = datetime(2026, 11, 29, 17, 0, tzinfo=UTC)


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(TODAY)


@pytest.fixture
def ids(client: TestClient, user_headers: dict[str, str]) -> dict[str, int]:
    return {
        "bank": create_account(client, user_headers, name="Banco A", opening_balance="9000000")[
            "id"
        ],
        "groceries": category_id(client, user_headers, "Alimentación", "Mercado"),
    }


def _card(client: TestClient, headers: dict[str, str], name: str, **fields: Any) -> int:
    return create_account(
        client, headers, name=name, type="credit_card", credit_limit="10000000", **fields
    )["id"]


def _purchase(
    client: TestClient,
    headers: dict[str, str],
    card: int,
    category: int,
    amount: str,
    day: str,
    kind: str = "expense",
) -> None:
    create_transaction(
        client,
        headers,
        kind=kind,
        account_id=card,
        category_id=category,
        amount=amount,
        occurred_on=day,
    )


def _pay(
    client: TestClient, headers: dict[str, str], source: int, card: int, amount: str, day: str
) -> None:
    create_transaction(
        client,
        headers,
        kind="transfer",
        from_account_id=source,
        to_account_id=card,
        amount=amount,
        occurred_on=day,
    )


def _statements(client: TestClient, headers: dict[str, str]) -> dict[str, Any]:
    response = client.get("/v1/reports/card-statements", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_the_estimated_statement_subtracts_later_payments(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    # Statement on the 20th, payment on the 5th: 1,800,000 owed on 20 Nov and 500,000 paid
    # on the 25th leave 1,300,000 due on 5 Dec.
    visa = _card(client, user_headers, "Tarjeta Visa", statement_day=20, payment_due_day=5)
    _purchase(client, user_headers, visa, ids["groceries"], "1000000", "2026-11-10")
    _purchase(client, user_headers, visa, ids["groceries"], "800000", "2026-11-20")
    _purchase(client, user_headers, visa, ids["groceries"], "250000", "2026-11-24")
    _purchase(client, user_headers, visa, ids["groceries"], "50000", "2026-11-26", "refund")
    _pay(client, user_headers, ids["bank"], visa, "500000", "2026-11-25")

    report = _statements(client, user_headers)

    assert report == {
        "on": "2026-11-29",
        "cards": [
            {
                "account_id": visa,
                "name": "Tarjeta Visa",
                "currency": "COP",
                "statement_day": 20,
                "payment_due_day": 5,
                "balance": "-1500000",
                "statement_on": "2026-11-20",
                "statement_balance": "-1800000",
                "payments_since_statement": "500000",
                "amount_due": "1300000",
                "due_on": "2026-12-05",
                "current_cycle": "200000",
                "is_estimate": True,
            }
        ],
    }


def test_payments_beyond_the_statement_leave_nothing_due(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    visa = _card(client, user_headers, "Tarjeta Visa", statement_day=20, payment_due_day=5)
    _purchase(client, user_headers, visa, ids["groceries"], "300000", "2026-11-03")
    _pay(client, user_headers, ids["bank"], visa, "400000", "2026-11-21")

    card = _statements(client, user_headers)["cards"][0]

    assert (card["amount_due"], card["balance"]) == ("0", "100000")


def test_without_statement_day_the_current_debt_is_due(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    card = _card(client, user_headers, "Master")
    _purchase(client, user_headers, card, ids["groceries"], "120000", "2026-11-28")

    statement = _statements(client, user_headers)["cards"][0]

    assert statement | {"account_id": None} == {
        "account_id": None,
        "name": "Master",
        "currency": "COP",
        "statement_day": None,
        "payment_due_day": None,
        "balance": "-120000",
        "statement_on": None,
        "statement_balance": None,
        "payments_since_statement": None,
        "amount_due": "120000",
        "due_on": None,
        "current_cycle": None,
        "is_estimate": True,
    }


def test_only_active_credit_cards_are_listed(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    archived = _card(client, user_headers, "Vieja")
    client.post(f"/v1/accounts/{archived}/archive", headers=user_headers)
    _card(client, user_headers, "Nueva")

    names = [card["name"] for card in _statements(client, user_headers)["cards"]]

    assert names == ["Nueva"]


@pytest.mark.parametrize(
    ("statement_day", "payment_day", "statement_on", "due_on"),
    [
        # Payment day before the statement day: next month.
        (20, 5, "2026-11-20", "2026-12-05"),
        # Payment day after the statement day: same month.
        (5, 25, "2026-11-05", "2026-11-25"),
        # The statement day has not come yet this month.
        (30, 15, "2026-10-30", "2026-11-15"),
        # Day 31 falls on the last day of shorter months.
        (31, 10, "2026-10-31", "2026-11-10"),
        # Today is a statement day: the payment comes in the next month.
        (29, 28, "2026-11-29", "2026-12-28"),
        (29, 29, "2026-11-29", "2026-12-29"),
    ],
)
def test_statement_and_due_dates(
    statement_day: int, payment_day: int, statement_on: str, due_on: str
) -> None:
    statement = last_statement_on(TODAY.date(), statement_day)
    assert statement.isoformat() == statement_on
    assert payment_due_after(statement, payment_day).isoformat() == due_on


def test_short_months_clamp_statement_and_due_dates() -> None:
    assert last_statement_on(date(2027, 3, 15), 31) == date(2027, 2, 28)
    assert last_statement_on(date(2028, 2, 29), 30) == date(2028, 2, 29)
    assert payment_due_after(date(2027, 1, 31), 30) == date(2027, 2, 28)


def test_card_statements_need_reports_read(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    def key(*scopes: str) -> dict[str, str]:
        created = client.post(
            "/v1/api-keys", json={"name": "Key", "scopes": list(scopes)}, headers=user_headers
        )
        return bearer(created.json()["key"])

    url = "/v1/reports/card-statements"
    assert client.get(url, headers=key("reports:read")).status_code == 200
    assert client.get(url, headers=key("accounts:read")).status_code == 403
