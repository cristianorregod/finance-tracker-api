from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.funds.domain import FundEntry, FundLedgerView, LinkedSpending
from app.transactions.domain import TransactionKind
from tests.support import (
    FrozenClock,
    UserFactory,
    auth_headers,
    bearer,
    category_id,
    create_account,
    create_transaction,
)

# Today is Sunday 2026-11-01 in Bogotá; tests move the clock forward.
TODAY = datetime(2026, 11, 1, 17, 0, tzinfo=UTC)


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(TODAY)


@pytest.fixture
def ids(client: TestClient, user_headers: dict[str, str]) -> dict[str, int]:
    def find(group: str, child: str | None = None) -> int:
        return category_id(client, user_headers, group, child)

    return {
        "bank": create_account(client, user_headers, name="Banco A", opening_balance="20000000")[
            "id"
        ],
        "fund": create_account(client, user_headers, name="Fondo de mercado", type="fund")["id"],
        "visa": create_account(
            client,
            user_headers,
            name="Tarjeta Visa",
            type="credit_card",
            credit_limit="10000000",
            statement_day=20,
            payment_due_day=5,
        )["id"],
        "groceries": find("Alimentación", "Mercado"),
        "restaurants": find("Alimentación", "Restaurantes"),
        "delivery": find("Alimentación", "Domicilios"),
        "food": find("Alimentación"),
        "rent": find("Vivienda", "Arriendo"),
        "salary": find("Ingresos", "Salario"),
    }


def _link(
    client: TestClient, headers: dict[str, str], account: int, *categories: int, **fields: Any
) -> Any:
    return client.put(
        f"/v1/accounts/{account}/fund-categories",
        json={"category_ids": list(categories), **fields},
        headers=headers,
    )


def _expense(
    client: TestClient, headers: dict[str, str], account: int, category: int, amount: str, day: str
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


def _transfer(
    client: TestClient, headers: dict[str, str], source: int, target: int, amount: str, day: str
) -> dict[str, Any]:
    return create_transaction(
        client,
        headers,
        kind="transfer",
        from_account_id=source,
        to_account_id=target,
        amount=amount,
        occurred_on=day,
    )


def _fund(
    client: TestClient, headers: dict[str, str], account: int, on: str | None = None
) -> dict[str, Any]:
    response = client.get("/v1/reports/funds", params={"on": on} if on else {}, headers=headers)
    assert response.status_code == 200, response.text
    return next(item for item in response.json()["funds"] if item["account_id"] == account)


def _move_clock(client: TestClient, headers: dict[str, str], clock: FrozenClock, day: str) -> None:
    """Move today to ``day`` and sign in again (access tokens last 15 minutes)."""
    clock.advance(datetime.fromisoformat(f"{day}T17:00:00+00:00") - clock.now())
    headers.update(auth_headers(client, "user@example.com"))


def _figures(fund: dict[str, Any]) -> tuple[str, str | None, str | None]:
    return fund["balance"], fund["available"], fund["payable"]


# --- Recetario ----------------------------------------------------------------------------


def test_recetario_4_2_grocery_fund_full_cycle(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int], clock: FrozenClock
) -> None:
    h, bank, fund, visa, groceries = (
        user_headers,
        ids["bank"],
        ids["fund"],
        ids["visa"],
        ids["groceries"],
    )
    linked = _link(client, h, fund, groceries)
    assert linked.status_code == 200, linked.text
    assert linked.json() == [
        {
            "category_id": groceries,
            "name": "Mercado",
            "parent_id": ids["food"],
            "starts_on": "2026-11-01",
            "ends_on": None,
        }
    ]
    client.put(
        "/v1/budgets/2026-11-01/lines",
        json={"lines": [{"category_id": groceries, "amount": "1000000"}]},
        headers=h,
    )

    def step(day: str) -> dict[str, Any]:
        _move_clock(client, h, clock, day)
        report = _fund(client, h, fund)
        # disponible = saldo − por pagar, always.
        assert int(report["balance"]) - int(report["available"]) == int(report["payable"])
        return report

    # 1. 1 Nov: Banco A → Fondo 1,000,000.
    _transfer(client, h, bank, fund, "1000000", "2026-11-01")
    assert _figures(step("2026-11-01")) == ("1000000", "1000000", "0")
    # 2. 3 Nov: Visa −300,000 · Mercado.
    _expense(client, h, visa, groceries, "300000", "2026-11-03")
    assert _figures(step("2026-11-03")) == ("1000000", "700000", "300000")
    # 3. 17 Nov: Visa −250,000 · Mercado.
    _expense(client, h, visa, groceries, "250000", "2026-11-17")
    assert _figures(step("2026-11-17")) == ("1000000", "450000", "550000")
    # 4. 24 Nov: Visa −200,000 · Mercado, after the 20 Nov statement.
    _expense(client, h, visa, groceries, "200000", "2026-11-24")
    november = step("2026-11-24")
    assert _figures(november) == ("1000000", "250000", "750000")
    assert november["cards"] == [
        {
            "account_id": visa,
            "name": "Tarjeta Visa",
            "statement_on": "2026-11-20",
            "statement_payable": "550000",
            "payable": "750000",
        }
    ]
    line = client.get("/v1/reports/budget-status", headers=h).json()["lines"][0]
    assert (line["spent"], line["limit"]) == ("750000", "1000000")
    assert line["fund"] == {"account_id": fund, "name": "Fondo de mercado", "available": "250000"}
    # 5. 1 Dec: Banco A → Fondo 1,000,000.
    _transfer(client, h, bank, fund, "1000000", "2026-12-01")
    december = step("2026-12-01")
    assert _figures(december) == ("2000000", "1250000", "750000")
    assert december["cards"][0]["statement_payable"] == "550000"
    # 6. 5 Dec: Fondo → Visa 550,000 (the 20 Nov statement): available does not change.
    _transfer(client, h, fund, visa, "550000", "2026-12-05")
    paid = step("2026-12-05")
    assert _figures(paid) == ("1450000", "1250000", "200000")
    assert (paid["cards"][0]["statement_payable"], paid["cards"][0]["payable"]) == ("0", "200000")
    assert paid["overpaid"] is False
    # 7. 31 Dec: "Conciliar saldo" with 8,000 of yield: an adjustment moves both figures.
    create_transaction(
        client,
        h,
        kind="adjustment",
        account_id=fund,
        amount="8000",
        description="Conciliación",
        occurred_on="2026-12-31",
    )
    reconciled = step("2026-12-31")
    assert _figures(reconciled) == ("1458000", "1258000", "200000")
    # December starts from the available money: 250,000 + 1,008,000 − 0.
    assert reconciled["this_period"] == {
        "available_at_start": "250000",
        "contributions": "1008000",
        "spending": "0",
        "available": "1258000",
    }
    # Adjustments are never income nor spending.
    flow = client.get(
        "/v1/reports/cash-flow", params={"from": "2026-12-01", "to": "2026-12-31"}, headers=h
    ).json()
    assert (flow["income"], flow["expenses"]) == ("0", "0")


def test_recetario_4_3_rent_fund_paid_from_the_fund(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    h, bank, rent = user_headers, ids["bank"], ids["rent"]
    # The fund already holds 2,000,000 (its opening balance is dated today, 1 Nov).
    fund = create_account(
        client, h, name="Fondo de arriendo", type="fund", opening_balance="2000000"
    )["id"]
    _link(client, h, fund, rent)
    client.put(
        "/v1/budgets/2026-11-01/lines",
        json={"lines": [{"category_id": rent, "amount": "2000000", "behavior": "fixed"}]},
        headers=h,
    )

    _expense(client, h, fund, rent, "2000000", "2026-11-01")
    assert _figures(_fund(client, h, fund, "2026-11-01")) == ("0", "0", "0")
    _transfer(client, h, bank, fund, "1000000", "2026-11-15")
    assert _figures(_fund(client, h, fund, "2026-11-15")) == ("1000000", "1000000", "0")
    _transfer(client, h, bank, fund, "1000000", "2026-11-30")
    assert _figures(_fund(client, h, fund, "2026-11-30")) == ("2000000", "2000000", "0")
    _expense(client, h, fund, rent, "2000000", "2026-12-01")
    assert _figures(_fund(client, h, fund, "2026-12-01")) == ("0", "0", "0")

    # The rent counts once as spending: 2,000,000 of 2,000,000.
    line = client.get("/v1/reports/budget-status", params={"on": "2026-11-30"}, headers=h).json()[
        "lines"
    ][0]
    assert (line["spent"], line["limit"], line["over_by"]) == ("2000000", "2000000", None)


# --- Rules --------------------------------------------------------------------------------


def test_spending_from_the_fund_in_other_categories_counts_once(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    h, fund = user_headers, ids["fund"]
    _link(client, h, fund, ids["groceries"])
    _transfer(client, h, ids["bank"], fund, "500000", "2026-11-01")
    _expense(client, h, fund, ids["restaurants"], "80000", "2026-11-02")
    _expense(client, h, fund, ids["groceries"], "100000", "2026-11-02")

    report = _fund(client, h, fund, "2026-11-02")

    assert _figures(report) == ("320000", "320000", "0")
    assert report["cards"] == []


def test_a_fund_can_go_negative_and_overpayments_are_flagged(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    h, fund, visa = user_headers, ids["fund"], ids["visa"]
    _link(client, h, fund, ids["groceries"])
    _transfer(client, h, ids["bank"], fund, "100000", "2026-11-01")

    created = client.post(
        "/v1/transactions",
        json={
            "kind": "expense",
            "account_id": visa,
            "category_id": ids["groceries"],
            "amount": "150000",
            "description": "Mercado",
            "occurred_on": "2026-11-03",
        },
        headers=h,
    )
    assert created.status_code == 201, created.text
    assert _figures(_fund(client, h, fund, "2026-11-03")) == ("100000", "-50000", "150000")
    # A purchase of another category paid from the fund leaves payable negative.
    _expense(client, h, visa, ids["restaurants"], "60000", "2026-11-04")
    _transfer(client, h, fund, visa, "210000", "2026-11-05")

    report = _fund(client, h, fund, "2026-11-05")

    assert _figures(report) == ("-110000", "-50000", "-60000")
    assert report["overpaid"] is True


def test_a_fund_without_links_only_shows_its_balance(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    _transfer(client, user_headers, ids["bank"], ids["fund"], "300000", "2026-11-01")

    report = _fund(client, user_headers, ids["fund"])

    assert report == {
        "account_id": ids["fund"],
        "name": "Fondo de mercado",
        "currency": "COP",
        "balance": "300000",
        "has_links": False,
        "categories": [],
        "available": None,
        "payable": None,
        "overpaid": False,
        "cards": [],
        "this_period": None,
    }


def test_unlinking_closes_the_link_without_rewriting_the_past(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int], clock: FrozenClock
) -> None:
    h, fund, visa, groceries = user_headers, ids["fund"], ids["visa"], ids["groceries"]
    _link(client, h, fund, groceries)
    _transfer(client, h, ids["bank"], fund, "1000000", "2026-11-01")
    _expense(client, h, visa, groceries, "300000", "2026-11-03")
    _move_clock(client, h, clock, "2026-11-10")

    unlinked = _link(client, h, fund)
    _expense(client, h, visa, groceries, "200000", "2026-11-12")

    assert unlinked.status_code == 200, unlinked.text
    assert unlinked.json() == []
    closed = client.get(
        f"/v1/accounts/{fund}/fund-categories", params={"include_closed": True}, headers=h
    ).json()
    assert [(item["starts_on"], item["ends_on"]) for item in closed] == [
        ("2026-11-01", "2026-11-10")
    ]
    assert _figures(_fund(client, h, fund, "2026-11-30"))[1:] == ("700000", "300000")

    # Linked to another fund, the category starts after the closed link: nothing counts twice.
    other = create_account(client, h, name="Otro fondo", type="fund")["id"]
    relinked = _link(client, h, other, groceries)
    assert relinked.json()[0]["starts_on"] == "2026-11-11"
    assert _fund(client, h, other, "2026-11-30")["available"] == "-200000"


def test_linking_again_in_the_same_fund_reopens_the_link(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    _link(client, user_headers, ids["fund"], ids["groceries"])
    _link(client, user_headers, ids["fund"])

    response = _link(client, user_headers, ids["fund"], ids["groceries"])

    assert [(item["starts_on"], item["ends_on"]) for item in response.json()] == [
        ("2026-11-01", None)
    ]


def test_a_category_is_covered_by_one_fund_counting_its_group(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    other = create_account(client, user_headers, name="Otro fondo", type="fund")["id"]
    _link(client, user_headers, ids["fund"], ids["groceries"])

    same = _link(client, user_headers, other, ids["groceries"])
    group = _link(client, user_headers, other, ids["food"])
    sibling = _link(client, user_headers, other, ids["restaurants"])

    assert same.status_code == 409, same.text
    assert group.status_code == 409, group.text
    assert sibling.status_code == 200, sibling.text


@pytest.mark.parametrize(
    ("account", "categories", "status"),
    [
        ("bank", ["groceries"], 422),
        ("usd_fund", ["groceries"], 422),
        ("fund", ["salary"], 422),
        ("fund", ["food", "groceries"], 422),
        ("fund", [None], 404),
        ("missing", ["groceries"], 404),
    ],
)
def test_invalid_links_are_rejected(
    client: TestClient,
    user_headers: dict[str, str],
    ids: dict[str, int],
    account: str,
    categories: list[str | None],
    status: int,
) -> None:
    ids["usd_fund"] = create_account(
        client, user_headers, name="Fondo USD", type="fund", currency="USD"
    )["id"]
    ids["missing"] = 999_999
    category_ids = [ids[name] if name else 999_999 for name in categories]

    response = _link(client, user_headers, ids[account], *category_ids)

    assert response.status_code == status, response.text


def test_links_with_unknown_fields_are_rejected(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    response = _link(client, user_headers, ids["fund"], ids["groceries"], note="x")
    assert response.status_code == 422


def test_links_keep_categories_and_funds_from_being_deleted(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    gifts = category_id(client, user_headers, "Regalos y donaciones")
    _link(client, user_headers, ids["fund"], gifts)

    category = client.delete(f"/v1/categories/{gifts}", headers=user_headers)
    account = client.delete(f"/v1/accounts/{ids['fund']}", headers=user_headers)

    assert category.status_code == 409, category.text
    assert account.status_code == 409, account.text
    assert "fund" in account.json()["error"]["message"]
    assert client.post(f"/v1/accounts/{ids['fund']}/archive", headers=user_headers).is_success


def test_merging_a_linked_category_moves_its_link(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    _link(client, user_headers, ids["fund"], ids["delivery"])

    merged = client.post(
        f"/v1/categories/{ids['delivery']}/merge",
        json={"target_id": ids["restaurants"]},
        headers=user_headers,
    )

    assert merged.status_code == 200, merged.text
    links = client.get(f"/v1/accounts/{ids['fund']}/fund-categories", headers=user_headers)
    assert [item["category_id"] for item in links.json()] == [ids["restaurants"]]


def test_merging_two_linked_categories_is_refused(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    other = create_account(client, user_headers, name="Otro fondo", type="fund")["id"]
    _link(client, user_headers, ids["fund"], ids["delivery"])
    _link(client, user_headers, other, ids["restaurants"])

    merged = client.post(
        f"/v1/categories/{ids['delivery']}/merge",
        json={"target_id": ids["restaurants"]},
        headers=user_headers,
    )

    assert merged.status_code == 409, merged.text


def test_fund_scopes(client: TestClient, user_headers: dict[str, str], ids: dict[str, int]) -> None:
    def key(*scopes: str) -> dict[str, str]:
        created = client.post(
            "/v1/api-keys", json={"name": "Key", "scopes": list(scopes)}, headers=user_headers
        )
        return bearer(created.json()["key"])

    accounts, reports = key("accounts:read"), key("reports:read", "transactions:write")
    url = f"/v1/accounts/{ids['fund']}/fund-categories"

    assert client.get(url, headers=accounts).status_code == 200
    assert client.get(url, headers=reports).status_code == 403
    assert client.get("/v1/reports/funds", headers=reports).status_code == 200
    assert client.get("/v1/reports/funds", headers=accounts).status_code == 403
    every = key("accounts:read", "reports:read", "transactions:write", "transactions:read")
    assert _link(client, every, ids["fund"], ids["groceries"]).status_code == 403


def test_other_users_funds_are_not_found(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int], create_user: UserFactory
) -> None:
    create_user("other@example.com")
    other = auth_headers(client, "other@example.com")
    url = f"/v1/accounts/{ids['fund']}/fund-categories"

    assert client.get(url, headers=other).status_code == 404
    assert (
        _link(client, other, ids["fund"], category_id(client, other, "Alimentación")).status_code
        == 404
    )
    assert client.get("/v1/reports/funds", headers=other).json()["funds"] == []


def test_available_equals_balance_minus_payable_on_any_day() -> None:
    first = datetime(2026, 11, 1).date()
    entries = [
        FundEntry(first, TransactionKind.TRANSFER, 1_000_00),
        FundEntry(first.replace(day=10), TransactionKind.TRANSFER, -300_00, 7, True),
        FundEntry(first.replace(day=12), TransactionKind.EXPENSE, -50_00),
        FundEntry(first.replace(day=15), TransactionKind.TRANSFER, -100_00, 8, False),
        FundEntry(first.replace(day=20), TransactionKind.ADJUSTMENT, 2_00),
    ]
    linked = [
        LinkedSpending(first.replace(day=3), 7, 400_00),
        LinkedSpending(first.replace(day=25), 9, 25_00),
    ]
    view = FundLedgerView(entries, linked, first)

    for day in range(1, 31):
        on = first.replace(day=day)
        payable = view.linked_with(7, on) + view.linked_with(9, on) - view.payments_to(7, on)
        assert view.balance_on(on) - view.available_on(on) == payable
    # Withdrawals to an asset account reduce the available money; card payments do not.
    assert (
        view.available_on(first.replace(day=30))
        == 1_000_00 - 400_00 - 50_00 - 100_00 + 2_00 - 25_00
    )
