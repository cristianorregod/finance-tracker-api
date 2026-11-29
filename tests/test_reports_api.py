from datetime import date
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.currencies.infrastructure import SqlAlchemyExchangeRateRepository
from app.currencies.service import ExchangeRateService
from tests.support import (
    FrozenClock,
    UserFactory,
    auth_headers,
    category_id,
    create_account,
    create_transaction,
)

# The frozen clock's "today" is 2026-01-15 (America/Bogota).


def _set_rate(app: FastAPI, clock: FrozenClock, day: str, rate: str) -> None:
    with app.state.session_factory() as session:
        service = ExchangeRateService(rates=SqlAlchemyExchangeRateRepository(session), clock=clock)
        service.set_manual_rate("USD", date.fromisoformat(day), rate)
        session.commit()


def _account(client: TestClient, headers: dict[str, str], account_id: int) -> dict[str, Any]:
    response = client.get(f"/v1/accounts/{account_id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _net_worth(client: TestClient, headers: dict[str, str]) -> dict[str, Any]:
    response = client.get("/v1/net-worth", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _totals(report: dict[str, Any]) -> tuple[str, str, str]:
    return report["assets"], report["liabilities"], report["net_worth"]


@pytest.fixture
def ids(client: TestClient, user_headers: dict[str, str]) -> dict[str, int]:
    return {
        "checking": create_account(
            client, user_headers, name="Checking", opening_balance="3000000"
        )["id"],
        "savings": create_account(client, user_headers, name="Savings", type="savings")["id"],
        "card": create_account(
            client, user_headers, name="Visa", type="credit_card", credit_limit="5000000"
        )["id"],
        "groceries": category_id(client, user_headers, "Alimentación", "Mercado"),
        "restaurants": category_id(client, user_headers, "Alimentación", "Restaurantes"),
        "clothes": category_id(client, user_headers, "Personal", "Ropa"),
        "taxes": category_id(client, user_headers, "Impuestos"),
        "salary": category_id(client, user_headers, "Ingresos", "Salario"),
    }


def _expense(
    client: TestClient,
    headers: dict[str, str],
    account: int,
    category: int,
    amount: str,
    day: str = "2026-01-10",
) -> dict[str, Any]:
    return create_transaction(
        client,
        headers,
        kind="expense",
        account_id=account,
        category_id=category,
        amount=amount,
        occurred_on=day,
    )


# --- Balances and invariants --------------------------------------------------------------


def test_balances_are_computed_from_movements(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    _expense(client, user_headers, ids["card"], ids["groceries"], "200000")

    card = _account(client, user_headers, ids["card"])
    checking = _account(client, user_headers, ids["checking"])

    assert (card["balance"], card["balance_base"]) == ("-200000", "-200000")
    assert card["available_credit"] == "4800000"
    assert (checking["balance"], checking["available_credit"]) == ("3000000", None)
    listed = {
        item["id"]: item["balance"]
        for item in client.get("/v1/accounts", headers=user_headers).json()
    }
    assert listed == {ids["checking"]: "3000000", ids["savings"]: "0", ids["card"]: "-200000"}


def test_a_card_purchase_increases_the_debt(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    before = _net_worth(client, user_headers)

    _expense(client, user_headers, ids["card"], ids["groceries"], "200000")

    after = _net_worth(client, user_headers)
    assert _totals(before) == ("3000000", "0", "3000000")
    assert _totals(after) == ("3000000", "-200000", "2800000")


def test_paying_the_card_does_not_change_net_worth(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    _expense(client, user_headers, ids["card"], ids["groceries"], "200000")
    before = _net_worth(client, user_headers)

    create_transaction(
        client,
        user_headers,
        kind="transfer",
        from_account_id=ids["checking"],
        to_account_id=ids["card"],
        amount="200000",
    )

    after = _net_worth(client, user_headers)
    assert after["net_worth"] == before["net_worth"] == "2800000"
    assert _totals(after) == ("2800000", "0", "2800000")
    assert _account(client, user_headers, ids["card"])["balance"] == "0"


def test_a_transfer_between_own_accounts_is_neutral(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    create_transaction(
        client,
        user_headers,
        kind="transfer",
        from_account_id=ids["checking"],
        to_account_id=ids["savings"],
        amount="1000000",
    )

    report = _net_worth(client, user_headers)
    assert _totals(report) == ("3000000", "0", "3000000")
    balances = {line["account_id"]: line["balance"] for line in report["accounts"]}
    assert balances[ids["checking"]] == "2000000"
    assert balances[ids["savings"]] == "1000000"


def test_editing_or_deleting_a_movement_recalculates_the_balance(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    expense = _expense(client, user_headers, ids["checking"], ids["groceries"], "100000")
    url = f"/v1/transactions/{expense['id']}"

    client.patch(url, json={"amount": "250000"}, headers=user_headers)
    edited = _account(client, user_headers, ids["checking"])["balance"]
    client.delete(url, headers=user_headers)
    deleted = _account(client, user_headers, ids["checking"])["balance"]

    assert (edited, deleted) == ("2750000", "3000000")


def test_foreign_balances_are_valued_with_the_most_recent_rate(
    app: FastAPI,
    clock: FrozenClock,
    client: TestClient,
    user_headers: dict[str, str],
    ids: dict[str, int],
) -> None:
    wallet = create_account(
        client, user_headers, name="USD Wallet", type="investment", currency="USD"
    )["id"]
    create_transaction(
        client,
        user_headers,
        kind="transfer",
        from_account_id=ids["checking"],
        to_account_id=wallet,
        amount="2050000",
        to_amount="500",
        occurred_on="2026-01-05",
    )
    _set_rate(app, clock, "2026-01-05", "4100")
    _set_rate(app, clock, "2026-01-14", "4300")
    _set_rate(app, clock, "2026-02-01", "9999")  # after today: not used yet

    report = _net_worth(client, user_headers)
    account = _account(client, user_headers, wallet)

    # 500 USD bought for 2,050,000 COP are now worth 2,150,000 COP: a 100,000 COP gain.
    assert (account["balance"], account["balance_base"]) == ("500", "2150000")
    assert _totals(report) == ("3100000", "0", "3100000")


def test_net_worth_needs_a_rate_for_foreign_balances(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    wallet = create_account(
        client, user_headers, name="USD Wallet", type="digital_wallet", currency="USD"
    )["id"]
    empty_wallet = _account(client, user_headers, wallet)
    create_transaction(
        client,
        user_headers,
        kind="transfer",
        from_account_id=ids["checking"],
        to_account_id=wallet,
        amount="410000",
        to_amount="100",
    )

    response = client.get("/v1/net-worth", headers=user_headers)

    assert empty_wallet["balance_base"] == "0"  # nothing to value, no rate needed
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "exchange_rate_missing"
    assert _account(client, user_headers, wallet)["balance_base"] is None


def test_net_worth_skips_excluded_accounts_but_keeps_archived_ones(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    create_account(
        client,
        user_headers,
        name="Shared",
        type="cash",
        include_in_net_worth=False,
        opening_balance="999",
    )
    old = create_account(client, user_headers, name="Old", type="cash", opening_balance="1000")
    client.post(f"/v1/accounts/{old['id']}/archive", headers=user_headers)

    report = _net_worth(client, user_headers)

    assert report["currency"] == "COP"
    assert _totals(report) == ("3001000", "0", "3001000")
    names = [line["name"] for line in report["accounts"]]
    assert "Shared" not in names
    assert "Old" in names


def test_a_fund_is_an_asset_that_pays_the_card_without_counting_twice(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    fund = create_account(client, user_headers, name="Fondo Ropa", type="fund")["id"]
    # Contribution, purchase on the card, card paid from the fund, then a reconciliation
    # that absorbs the fund's yield.
    create_transaction(
        client,
        user_headers,
        kind="transfer",
        from_account_id=ids["checking"],
        to_account_id=fund,
        amount="500000",
        occurred_on="2026-01-02",
    )
    _expense(client, user_headers, ids["card"], ids["clothes"], "180000", "2026-01-05")
    create_transaction(
        client,
        user_headers,
        kind="transfer",
        from_account_id=fund,
        to_account_id=ids["card"],
        amount="180000",
        occurred_on="2026-01-08",
    )
    create_transaction(
        client,
        user_headers,
        kind="adjustment",
        account_id=fund,
        amount="1500",
        description="Ajuste de conciliación",
        occurred_on="2026-01-12",
    )

    assert _account(client, user_headers, fund)["balance"] == "321500"
    report = _net_worth(client, user_headers)
    assert _totals(report) == ("2821500", "0", "2821500")
    lines = {line["account_id"]: line for line in report["accounts"]}
    assert (lines[fund]["kind"], lines[fund]["balance"]) == ("asset", "321500")
    cash_flow = client.get(
        "/v1/reports/cash-flow",
        params={"from": "2026-01-01", "to": "2026-01-31"},
        headers=user_headers,
    ).json()
    # Only the card purchase counts: transfers and the adjustment are neither income nor
    # spending.
    assert (cash_flow["income"], cash_flow["expenses"]) == ("0", "180000")
    spending = client.get(
        "/v1/reports/spending-by-category",
        params={"from": "2026-01-01", "to": "2026-01-31"},
        headers=user_headers,
    ).json()
    assert spending["total"] == "180000"


def test_reports_only_include_the_callers_data(
    client: TestClient,
    user_headers: dict[str, str],
    create_user: UserFactory,
    ids: dict[str, int],
) -> None:
    create_user("other@example.com")
    other = auth_headers(client, "other@example.com")

    report = _net_worth(client, other)
    spending = client.get(
        "/v1/reports/spending-by-category",
        params={"from": "2026-01-01", "to": "2026-12-31"},
        headers=other,
    ).json()

    assert _totals(report) == ("0", "0", "0")
    assert report["accounts"] == []
    assert spending == {"currency": "COP", "total": "0", "groups": []}


# --- Cash flow and spending ---------------------------------------------------------------


@pytest.fixture
def activity(
    app: FastAPI,
    clock: FrozenClock,
    client: TestClient,
    user_headers: dict[str, str],
    ids: dict[str, int],
) -> None:
    _set_rate(app, clock, "2026-01-01", "4000")
    wallet = create_account(
        client, user_headers, name="USD Wallet", type="digital_wallet", currency="USD"
    )["id"]
    create_transaction(
        client,
        user_headers,
        kind="income",
        account_id=ids["checking"],
        category_id=ids["salary"],
        amount="5000000",
        occurred_on="2026-01-02",
    )
    _expense(client, user_headers, ids["card"], ids["groceries"], "200000", "2026-01-05")
    _expense(client, user_headers, ids["card"], ids["restaurants"], "90000", "2026-01-06")
    _expense(client, user_headers, ids["card"], ids["clothes"], "120000", "2026-01-07")
    create_transaction(
        client,
        user_headers,
        kind="refund",
        account_id=ids["card"],
        category_id=ids["clothes"],
        amount="20000",
        occurred_on="2026-01-08",
    )
    _expense(client, user_headers, ids["checking"], ids["taxes"], "300000", "2026-03-10")
    # 10 USD at 4,000 COP.
    _expense(client, user_headers, wallet, ids["restaurants"], "10", "2026-03-11")
    # Transfers and adjustments never count.
    create_transaction(
        client,
        user_headers,
        kind="transfer",
        from_account_id=ids["checking"],
        to_account_id=ids["card"],
        amount="390000",
        occurred_on="2026-01-20",
    )
    create_transaction(
        client,
        user_headers,
        kind="adjustment",
        account_id=ids["checking"],
        amount="-5000",
        occurred_on="2026-01-21",
    )


@pytest.mark.usefixtures("activity")
def test_cash_flow_per_month(client: TestClient, user_headers: dict[str, str]) -> None:
    response = client.get(
        "/v1/reports/cash-flow",
        params={"from": "2026-01-01", "to": "2026-03-31"},
        headers=user_headers,
    )

    assert response.status_code == 200
    assert response.json() == {
        "currency": "COP",
        "months": [
            {"month": "2026-01", "income": "5000000", "expenses": "390000", "net": "4610000"},
            {"month": "2026-02", "income": "0", "expenses": "0", "net": "0"},
            {"month": "2026-03", "income": "0", "expenses": "340000", "net": "-340000"},
        ],
        "income": "5000000",
        "expenses": "730000",
        "net": "4270000",
    }


@pytest.mark.usefixtures("activity")
def test_spending_by_category(client: TestClient, user_headers: dict[str, str]) -> None:
    response = client.get(
        "/v1/reports/spending-by-category",
        params={"from": "2026-01-01", "to": "2026-03-31"},
        headers=user_headers,
    )

    assert response.status_code == 200
    body = response.json()
    assert body["currency"] == "COP"
    assert body["total"] == "730000"
    groups = {group["name"]: group for group in body["groups"]}
    assert [group["name"] for group in body["groups"]] == ["Alimentación", "Impuestos", "Personal"]
    assert groups["Alimentación"]["amount"] == "330000"
    assert [(item["name"], item["amount"]) for item in groups["Alimentación"]["categories"]] == [
        ("Mercado", "200000"),
        ("Restaurantes", "130000"),
    ]
    assert (groups["Impuestos"]["amount"], groups["Impuestos"]["categories"]) == ("300000", [])
    assert [(item["name"], item["amount"]) for item in groups["Personal"]["categories"]] == [
        ("Ropa", "100000")
    ]


@pytest.mark.usefixtures("activity")
def test_spending_respects_the_date_range(client: TestClient, user_headers: dict[str, str]) -> None:
    body = client.get(
        "/v1/reports/spending-by-category",
        params={"from": "2026-03-01", "to": "2026-03-31"},
        headers=user_headers,
    ).json()

    assert body["total"] == "340000"
    assert [(group["name"], group["amount"]) for group in body["groups"]] == [
        ("Impuestos", "300000"),
        ("Alimentación", "40000"),
    ]


@pytest.mark.parametrize("path", ["/v1/reports/cash-flow", "/v1/reports/spending-by-category"])
def test_reports_validate_the_range(
    client: TestClient, user_headers: dict[str, str], path: str
) -> None:
    inverted = client.get(
        path, params={"from": "2026-02-01", "to": "2026-01-01"}, headers=user_headers
    )
    missing = client.get(path, params={"from": "2026-02-01"}, headers=user_headers)

    assert inverted.status_code == missing.status_code == 422
    assert "'from' must be on or before 'to'" in inverted.json()["error"]["message"]


def test_reports_require_authentication(client: TestClient) -> None:
    assert client.get("/v1/net-worth").status_code == 401
    assert client.get("/v1/reports/cash-flow").status_code == 401
    assert client.get("/v1/reports/spending-by-category").status_code == 401
