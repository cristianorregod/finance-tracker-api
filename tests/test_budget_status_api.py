from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.budgets.domain import half_ranges, planned_through
from app.budgets.infrastructure import BudgetPeriodModel
from tests.support import FrozenClock, bearer, category_id, create_account, create_transaction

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
        "visa": create_account(
            client,
            user_headers,
            name="Tarjeta Visa",
            type="credit_card",
            credit_limit="10000000",
            statement_day=20,
            payment_due_day=5,
        )["id"],
        "rent": find("Vivienda", "Arriendo"),
        "utilities": find("Vivienda", "Servicios públicos"),
        "housing": find("Vivienda"),
        "vehicle": find("Créditos", "Vehículo"),
        "groceries": find("Alimentación", "Mercado"),
        "restaurants": find("Alimentación", "Restaurantes"),
        "food": find("Alimentación"),
        "taxi": find("Transporte", "Taxi y transporte público"),
        "clothes": find("Personal", "Ropa"),
        "gifts": find("Regalos y donaciones"),
        "salary": find("Ingresos", "Salario"),
    }


def _movement(
    client: TestClient,
    headers: dict[str, str],
    kind: str,
    account: int,
    category: int | None,
    amount: str,
    day: str,
) -> dict[str, Any]:
    fields: dict[str, Any] = {"kind": kind, "account_id": account, "amount": amount}
    if category is not None:
        fields["category_id"] = category
    return create_transaction(client, headers, occurred_on=day, **fields)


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


def _line(category: int, amount: str, behavior: str = "variable", **fields: Any) -> dict[str, Any]:
    return {"category_id": category, "amount": amount, "behavior": behavior, **fields}


def _replace(
    client: TestClient, headers: dict[str, str], starts_on: str, *lines: dict[str, Any]
) -> dict[str, Any]:
    response = client.put(
        f"/v1/budgets/{starts_on}/lines", json={"lines": list(lines)}, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()


def _status(client: TestClient, headers: dict[str, str], on: str | None = None) -> dict[str, Any]:
    params = {"on": on} if on else {}
    response = client.get("/v1/reports/budget-status", params=params, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _by_category(status: dict[str, Any]) -> dict[int, dict[str, Any]]:
    return {line["category_id"]: line for line in status["lines"]}


def _period_count(app: FastAPI) -> int:
    with app.state.session_factory() as session:
        return session.scalar(select(func.count()).select_from(BudgetPeriodModel)) or 0


# --- Recetario ----------------------------------------------------------------------------


def test_recetario_4_1_monthly_budget_from_payday(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int], app: FastAPI
) -> None:
    put = client.put(
        "/v1/budget-settings", json={"start_day": 25, "fixed_ramp_days": 10}, headers=user_headers
    )
    assert put.status_code == 200, put.text
    # Step 1: "Guardar montos".
    _replace(
        client,
        user_headers,
        "2026-11-25",
        _line(ids["rent"], "2000000", "fixed"),
        _line(ids["utilities"], "300000", "fixed"),
        _line(ids["vehicle"], "1200000", "fixed"),
        _line(ids["groceries"], "1000000"),
        _line(ids["restaurants"], "400000"),
    )
    # Step 2: day 6 (30 Nov), 2,600,000 spent.
    _movement(client, user_headers, "expense", ids["bank"], ids["rent"], "2000000", "2026-11-25")
    _movement(
        client, user_headers, "expense", ids["bank"], ids["utilities"], "300000", "2026-11-26"
    )
    _movement(
        client, user_headers, "expense", ids["visa"], ids["groceries"], "300000", "2026-11-28"
    )

    status = _status(client, user_headers)

    assert status["currency"] == "COP"
    assert status["has_budget"] is True
    assert status["period"] == {
        "starts_on": "2026-11-25",
        "ends_on": "2026-12-24",
        "days": 30,
        "day": 6,
        "is_saved": True,
        "inherited_from": None,
    }
    assert status["totals"] == {
        "budget": "4900000",
        "fixed": "3500000",
        "variable": "1400000",
        "spent": "2600000",
        "unbudgeted": "0",
        "remaining": "2300000",
        # 3,500,000 × 6 ÷ 10 + 1,400,000 × 6 ÷ 30
        "planned_today": "2380000",
        "pace_diff": "220000",
        "pace_status": "over",
    }
    lines = _by_category(status)
    assert lines[ids["groceries"]] == {
        "category_id": ids["groceries"],
        "name": "Mercado",
        "parent_id": ids["food"],
        "is_group": False,
        "behavior": "variable",
        "rollover": False,
        "amount": "1000000",
        "carry": "0",
        "limit": "1000000",
        "spent": "300000",
        "remaining": "700000",
        "over_by": None,
        "over_percent": None,
        "pace_today": "200000",
        "fund": None,
    }
    assert lines[ids["rent"]]["pace_today"] is None
    assert lines[ids["rent"]]["spent"] == "2000000"
    # Step 3: by half.
    assert status["halves"] == [
        {
            "starts_on": "2026-11-25",
            "ends_on": "2026-12-09",
            "planned": "4200000",
            "spent": "2600000",
        },
        {"starts_on": "2026-12-10", "ends_on": "2026-12-24", "planned": "700000", "spent": "0"},
    ]
    assert len(status["planned_by_day"]) == 30
    assert status["planned_by_day"][5] == {"date": "2026-11-30", "planned": "2380000"}
    assert status["planned_by_day"][-1] == {"date": "2026-12-24", "planned": "4900000"}

    # Step 4: 25 Dec, no changes: the new period inherits the lines without saving anything.
    december = _status(client, user_headers, on="2026-12-25")
    assert december["period"] | {"day": None} == {
        "starts_on": "2026-12-25",
        "ends_on": "2027-01-24",
        "days": 31,
        "day": None,
        "is_saved": False,
        "inherited_from": "2026-11-25",
    }
    assert len(december["lines"]) == 5
    assert _period_count(app) == 1
    edited = client.put(
        f"/v1/budgets/2026-12-25/lines/{ids['groceries']}",
        json={"amount": "1100000"},
        headers=user_headers,
    )
    assert edited.json()["is_saved"] is True
    assert _period_count(app) == 2


def test_recetario_4_7_unbudgeted_spending(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int], app: FastAPI
) -> None:
    # The current period (November) inherits October's budget.
    _replace(client, user_headers, "2026-10-01", _line(ids["groceries"], "1000000"))

    # Step 1: never blocks.
    _movement(client, user_headers, "expense", ids["visa"], ids["gifts"], "120000", "2026-11-20")

    # Step 2.
    status = _status(client, user_headers)
    assert status["period"]["inherited_from"] == "2026-10-01"
    assert status["unbudgeted"] == {
        "total": "120000",
        "categories": [
            {
                "category_id": ids["gifts"],
                "name": "Regalos y donaciones",
                "parent_id": None,
                "spent": "120000",
                "suggested_amount": "150000",
            }
        ],
    }
    assert status["totals"]["spent"] == "120000"
    # 120,000 spent against 1,000,000 × 30 ÷ 30 planned.
    assert status["totals"]["pace_diff"] == "-880000"
    assert status["totals"]["pace_status"] == "under"

    # Step 3: "Crear presupuesto" saves the inherited period with a variable line.
    created = client.put(
        f"/v1/budgets/2026-11-01/lines/{ids['gifts']}",
        json={"amount": "150000"},
        headers=user_headers,
    )
    assert created.status_code == 200, created.text
    assert created.json()["is_saved"] is True
    after = _status(client, user_headers)
    assert after["unbudgeted"] == {"total": "0", "categories": []}
    gifts = _by_category(after)[ids["gifts"]]
    assert (gifts["behavior"], gifts["limit"], gifts["spent"]) == ("variable", "150000", "120000")
    assert _by_category(after)[ids["groceries"]]["amount"] == "1000000"

    # Undo.
    undone = client.delete(f"/v1/budgets/2026-11-01/lines/{ids['gifts']}", headers=user_headers)
    assert undone.status_code == 204
    assert _status(client, user_headers)["unbudgeted"]["total"] == "120000"


# --- Spending -----------------------------------------------------------------------------


def test_lines_and_unbudgeted_add_up_to_the_total_spent(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    _replace(
        client,
        user_headers,
        "2026-11-01",
        _line(ids["food"], "1500000"),
        _line(ids["rent"], "2000000", "fixed"),
    )
    bank, visa = ids["bank"], ids["visa"]
    _movement(client, user_headers, "expense", visa, ids["groceries"], "300000", "2026-11-03")
    _movement(client, user_headers, "expense", visa, ids["restaurants"], "100000", "2026-11-04")
    _movement(client, user_headers, "refund", visa, ids["restaurants"], "20000", "2026-11-05")
    _movement(client, user_headers, "expense", bank, ids["rent"], "2000000", "2026-11-01")
    _movement(client, user_headers, "expense", bank, ids["taxi"], "50000", "2026-11-06")
    # A refund without its purchase in the period: negative unbudgeted spending.
    _movement(client, user_headers, "refund", visa, ids["clothes"], "30000", "2026-11-07")
    # Neither spending nor income for the budget: card payments, transfers, adjustments.
    _transfer(client, user_headers, bank, visa, "500000", "2026-11-10")
    _movement(client, user_headers, "adjustment", bank, None, "10000", "2026-11-11")
    _movement(client, user_headers, "income", bank, ids["salary"], "5000000", "2026-11-15")
    # Outside the period.
    _movement(client, user_headers, "expense", visa, ids["groceries"], "999000", "2026-12-01")

    status = _status(client, user_headers)

    lines = _by_category(status)
    assert lines[ids["food"]]["spent"] == "380000"
    assert lines[ids["rent"]]["spent"] == "2000000"
    assert status["totals"]["spent"] == "2400000"
    assert status["unbudgeted"]["total"] == "20000"
    assert [item["category_id"] for item in status["unbudgeted"]["categories"]] == [ids["taxi"]]
    assert sum(int(line["spent"]) for line in status["lines"]) + 20000 == 2400000

    # Moving a category with its own line into a group with a group line: the category keeps
    # its spending and the group line does not count it again.
    moved = client.patch(
        f"/v1/categories/{ids['rent']}", json={"parent_id": ids["food"]}, headers=user_headers
    )
    assert moved.status_code == 200, moved.text
    regrouped = _by_category(_status(client, user_headers))
    assert (regrouped[ids["food"]]["spent"], regrouped[ids["rent"]]["spent"]) == (
        "380000",
        "2000000",
    )


def test_overspending_is_flagged_never_blocked(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    _replace(client, user_headers, "2026-11-01", _line(ids["groceries"], "100000"))

    created = client.post(
        "/v1/transactions",
        json={
            "kind": "expense",
            "account_id": ids["visa"],
            "category_id": ids["groceries"],
            "amount": "112500",
            "description": "Mercado",
            "occurred_on": "2026-11-20",
        },
        headers=user_headers,
    )

    assert created.status_code == 201, created.text
    groceries = _by_category(_status(client, user_headers))[ids["groceries"]]
    assert (groceries["over_by"], groceries["over_percent"], groceries["remaining"]) == (
        "12500",
        13,
        "-12500",
    )


# --- Rollover -----------------------------------------------------------------------------


def test_rollover_accumulates_and_can_be_negative(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    _replace(
        client,
        user_headers,
        "2026-09-01",
        _line(ids["groceries"], "1000000", rollover=True),
        _line(ids["restaurants"], "400000"),
    )
    visa = ids["visa"]
    _movement(client, user_headers, "expense", visa, ids["groceries"], "800000", "2026-09-10")
    _movement(client, user_headers, "expense", visa, ids["restaurants"], "300000", "2026-09-10")
    _movement(client, user_headers, "expense", visa, ids["groceries"], "1500000", "2026-10-10")

    september = _by_category(_status(client, user_headers, on="2026-09-15"))
    october = _by_category(_status(client, user_headers, on="2026-10-15"))
    november = _by_category(_status(client, user_headers, on="2026-11-15"))

    assert september[ids["groceries"]]["carry"] == "0"
    assert (october[ids["groceries"]]["carry"], october[ids["groceries"]]["limit"]) == (
        "200000",
        "1200000",
    )
    # Without rollover nothing carries over.
    assert october[ids["restaurants"]]["carry"] == "0"
    # 1,200,000 − 1,500,000 carries into November.
    assert (november[ids["groceries"]]["carry"], november[ids["groceries"]]["limit"]) == (
        "-300000",
        "700000",
    )


def test_rollover_stops_where_the_chain_breaks(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    _replace(client, user_headers, "2026-09-01", _line(ids["groceries"], "1000000", rollover=True))
    _replace(client, user_headers, "2026-10-01", _line(ids["groceries"], "1000000"))
    _movement(client, user_headers, "expense", ids["visa"], ids["groceries"], "1", "2026-09-10")

    october = _by_category(_status(client, user_headers, on="2026-10-15"))
    november = _by_category(_status(client, user_headers, on="2026-11-15"))

    assert october[ids["groceries"]]["carry"] == "999999"
    assert november[ids["groceries"]]["carry"] == "0"


# --- Pace ---------------------------------------------------------------------------------


@pytest.mark.parametrize("days", [28, 29, 30, 31, 12])
@pytest.mark.parametrize("ramp_days", [1, 10, 15])
def test_planned_spending_is_exact_and_never_decreases(days: int, ramp_days: int) -> None:
    fixed, variable = 350_000_013, 140_000_007

    planned = [
        planned_through(day, fixed=fixed, variable=variable, days=days, ramp_days=ramp_days)
        for day in range(0, days + 1)
    ]

    assert planned[0] == 0
    assert planned[days] == fixed + variable
    assert all(earlier <= later for earlier, later in zip(planned, planned[1:], strict=False))
    ramp = min(ramp_days, days)
    # Fixed expenses are planned in full on day R.
    assert planned[ramp] == fixed + variable * ramp // days
    halves = [planned[last] - planned[first - 1] for first, last in half_ranges(days)]
    assert sum(halves) == fixed + variable


def test_reading_the_status_never_saves_a_period(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int], app: FastAPI
) -> None:
    _replace(client, user_headers, "2026-09-01", _line(ids["groceries"], "1000000"))

    status = _status(client, user_headers)

    assert status["period"]["inherited_from"] == "2026-09-01"
    assert status["period"]["is_saved"] is False
    assert _period_count(app) == 1


def test_without_a_budget_everything_is_unbudgeted(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    _movement(client, user_headers, "expense", ids["visa"], ids["taxi"], "50000", "2026-11-06")

    status = _status(client, user_headers)

    assert status["has_budget"] is False
    assert status["lines"] == []
    assert status["period"]["inherited_from"] is None
    assert (status["totals"]["budget"], status["totals"]["spent"]) == ("0", "50000")
    assert status["unbudgeted"]["categories"][0]["suggested_amount"] == "50000"


# --- Daily spending -----------------------------------------------------------------------


def test_daily_spending_matches_spending_by_category(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    visa, bank = ids["visa"], ids["bank"]
    _movement(client, user_headers, "expense", visa, ids["groceries"], "300000", "2026-11-03")
    _movement(client, user_headers, "expense", visa, ids["groceries"], "250000", "2026-11-17")
    _movement(client, user_headers, "refund", visa, ids["groceries"], "50000", "2026-11-17")
    _movement(client, user_headers, "expense", bank, ids["rent"], "2000000", "2026-11-30")
    _transfer(client, user_headers, bank, visa, "300000", "2026-11-17")
    _movement(client, user_headers, "expense", bank, ids["rent"], "2000000", "2026-12-01")

    response = client.get(
        "/v1/reports/daily-spending",
        params={"from": "2026-11-01", "to": "2026-11-30"},
        headers=user_headers,
    )

    assert response.status_code == 200, response.text
    report = response.json()
    assert (report["currency"], report["from"], report["to"]) == ("COP", "2026-11-01", "2026-11-30")
    assert len(report["days"]) == 30
    assert report["days"][0] == {"date": "2026-11-01", "amount": "0", "cumulative": "0"}
    assert report["days"][2] == {"date": "2026-11-03", "amount": "300000", "cumulative": "300000"}
    assert report["days"][16] == {"date": "2026-11-17", "amount": "200000", "cumulative": "500000"}
    assert report["days"][-1]["cumulative"] == report["total"] == "2500000"
    by_category = client.get(
        "/v1/reports/spending-by-category",
        params={"from": "2026-11-01", "to": "2026-11-30"},
        headers=user_headers,
    ).json()
    assert by_category["total"] == report["total"]


@pytest.mark.parametrize(
    ("params", "status"),
    [
        ({"from": "2026-09-01", "to": "2026-12-01"}, 200),
        ({"from": "2026-09-01", "to": "2026-12-02"}, 422),
        ({"from": "2026-11-02", "to": "2026-11-01"}, 422),
        ({"from": "2026-11-01"}, 422),
    ],
)
def test_daily_spending_covers_at_most_92_days(
    client: TestClient, user_headers: dict[str, str], params: dict[str, str], status: int
) -> None:
    response = client.get("/v1/reports/daily-spending", params=params, headers=user_headers)
    assert response.status_code == status, response.text


def test_planning_reports_need_reports_read(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    def key(*scopes: str) -> dict[str, str]:
        created = client.post(
            "/v1/api-keys", json={"name": "Key", "scopes": list(scopes)}, headers=user_headers
        )
        return bearer(created.json()["key"])

    reader, other = key("reports:read"), key("transactions:read", "accounts:read")
    urls = [
        "/v1/reports/budget-status",
        "/v1/reports/daily-spending?from=2026-11-01&to=2026-11-30",
    ]
    for url in urls:
        assert client.get(url, headers=reader).status_code == 200
        assert client.get(url, headers=other).status_code == 403
