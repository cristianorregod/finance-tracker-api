from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.budgets.domain import natural_period
from app.budgets.infrastructure import BudgetLineModel, BudgetPeriodModel
from tests.support import FrozenClock, UserFactory, auth_headers, bearer, category_id

# Today is Sunday 2026-11-29 in Bogotá.
TODAY = datetime(2026, 11, 29, 17, 0, tzinfo=UTC)


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(TODAY)


@pytest.fixture
def cats(client: TestClient, user_headers: dict[str, str]) -> dict[str, int]:
    def find(group: str, child: str | None = None) -> int:
        return category_id(client, user_headers, group, child)

    return {
        "rent": find("Vivienda", "Arriendo"),
        "utilities": find("Vivienda", "Servicios públicos"),
        "housing": find("Vivienda"),
        "vehicle": find("Créditos", "Vehículo"),
        "groceries": find("Alimentación", "Mercado"),
        "restaurants": find("Alimentación", "Restaurantes"),
        "delivery": find("Alimentación", "Domicilios"),
        "food": find("Alimentación"),
        "gifts": find("Regalos y donaciones"),
        "salary": find("Ingresos", "Salario"),
    }


def _settings(client: TestClient, headers: dict[str, str], **values: int) -> dict[str, Any]:
    payload = {"start_day": 1, "fixed_ramp_days": 10, **values}
    response = client.put("/v1/budget-settings", json=payload, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _line(category: int, amount: str, behavior: str = "variable", **fields: Any) -> dict[str, Any]:
    return {"category_id": category, "amount": amount, "behavior": behavior, **fields}


def _replace(
    client: TestClient, headers: dict[str, str], starts_on: str, *lines: dict[str, Any]
) -> Any:
    return client.put(
        f"/v1/budgets/{starts_on}/lines", json={"lines": list(lines)}, headers=headers
    )


def _amounts(budget: dict[str, Any]) -> dict[int, str]:
    return {line["category_id"]: line["amount"] for line in budget["lines"]}


def _saved_lines(app: FastAPI, starts_on: str) -> dict[int, tuple[int, str]]:
    """Lines stored for the saved period starting on ``starts_on``: amount (minor units) and
    behavior by category."""
    with app.state.session_factory() as session:
        rows = session.execute(
            select(BudgetLineModel.category_id, BudgetLineModel.amount, BudgetLineModel.behavior)
            .join(BudgetPeriodModel, BudgetLineModel.period_id == BudgetPeriodModel.id)
            .where(BudgetPeriodModel.starts_on == date.fromisoformat(starts_on))
        )
        return {category: (amount, behavior) for category, amount, behavior in rows}


def _count(app: FastAPI, model: type) -> int:
    with app.state.session_factory() as session:
        return session.scalar(select(func.count()).select_from(model)) or 0


# --- Periods ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("on", "start_day", "expected"),
    [
        # Calendar months of 28, 29, 30 and 31 days.
        ("2026-02-10", 1, ("2026-02-01", "2026-02-28")),
        ("2028-02-29", 1, ("2028-02-01", "2028-02-29")),
        ("2026-04-30", 1, ("2026-04-01", "2026-04-30")),
        ("2026-01-31", 1, ("2026-01-01", "2026-01-31")),
        # From the 25th to the 24th of the next month.
        ("2026-11-25", 25, ("2026-11-25", "2026-12-24")),
        ("2026-12-24", 25, ("2026-11-25", "2026-12-24")),
        ("2026-02-10", 25, ("2026-01-25", "2026-02-24")),
        ("2026-02-25", 25, ("2026-02-25", "2026-03-24")),
        ("2028-02-26", 25, ("2028-02-25", "2028-03-24")),
        ("2027-01-03", 25, ("2026-12-25", "2027-01-24")),
        ("2026-03-28", 28, ("2026-03-28", "2026-04-27")),
    ],
)
def test_natural_periods_run_from_the_start_day_to_the_day_before(
    on: str, start_day: int, expected: tuple[str, str]
) -> None:
    starts_on, ends_on = natural_period(date.fromisoformat(on), start_day)
    assert (starts_on.isoformat(), ends_on.isoformat()) == expected


# --- Settings -----------------------------------------------------------------------------


def test_settings_default_to_the_calendar_month(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    response = client.get("/v1/budget-settings", headers=user_headers)

    assert response.status_code == 200, response.text
    assert response.json() == {"start_day": 1, "fixed_ramp_days": 10}


def test_settings_can_be_changed(client: TestClient, user_headers: dict[str, str]) -> None:
    assert _settings(client, user_headers, start_day=25, fixed_ramp_days=7) == {
        "start_day": 25,
        "fixed_ramp_days": 7,
    }
    assert client.get("/v1/budget-settings", headers=user_headers).json() == {
        "start_day": 25,
        "fixed_ramp_days": 7,
    }


@pytest.mark.parametrize(
    "payload",
    [
        {"start_day": 29, "fixed_ramp_days": 10},
        {"start_day": 0, "fixed_ramp_days": 10},
        {"start_day": 1, "fixed_ramp_days": 16},
        {"start_day": 1, "fixed_ramp_days": 0},
        {"start_day": 1},
        {"start_day": 1, "fixed_ramp_days": 10, "currency": "COP"},
    ],
)
def test_invalid_settings_are_rejected(
    client: TestClient, user_headers: dict[str, str], payload: dict[str, Any]
) -> None:
    response = client.put("/v1/budget-settings", json=payload, headers=user_headers)
    assert response.status_code == 422, response.text


def test_changing_the_start_day_freezes_the_current_period(
    client: TestClient,
    user_headers: dict[str, str],
    cats: dict[str, int],
    clock: FrozenClock,
    app: FastAPI,
) -> None:
    clock.advance(days=-19)  # 2026-11-10
    october = _replace(client, user_headers, "2026-10-01", _line(cats["groceries"], "1000000"))
    assert october.status_code == 200, october.text

    _settings(client, user_headers, start_day=25)

    # November keeps its dates and was saved with the lines it inherited from October.
    assert _count(app, BudgetPeriodModel) == 2
    misplaced = _replace(client, user_headers, "2026-11-25", _line(cats["groceries"], "1"))
    assert misplaced.status_code == 422, misplaced.text
    november = _replace(client, user_headers, "2026-11-01", _line(cats["groceries"], "900000"))
    assert (november.json()["starts_on"], november.json()["ends_on"]) == (
        "2026-11-01",
        "2026-11-30",
    )
    # A transition period runs until the day before the new start day.
    transition = _replace(client, user_headers, "2026-12-01", _line(cats["groceries"], "800000"))
    assert transition.status_code == 200, transition.text
    assert transition.json()["ends_on"] == "2026-12-24"
    following = _replace(client, user_headers, "2026-12-25", _line(cats["groceries"], "700000"))
    assert (following.json()["starts_on"], following.json()["ends_on"]) == (
        "2026-12-25",
        "2027-01-24",
    )


def test_keeping_the_start_day_saves_nothing(
    client: TestClient, user_headers: dict[str, str], cats: dict[str, int], app: FastAPI
) -> None:
    _replace(client, user_headers, "2026-10-01", _line(cats["groceries"], "1000000"))

    _settings(client, user_headers, start_day=1, fixed_ramp_days=5)

    assert _count(app, BudgetPeriodModel) == 1


def test_without_a_budget_a_new_start_day_applies_at_once(
    client: TestClient, user_headers: dict[str, str], cats: dict[str, int], app: FastAPI
) -> None:
    _settings(client, user_headers, start_day=25)

    assert _count(app, BudgetPeriodModel) == 0
    response = _replace(client, user_headers, "2026-11-25", _line(cats["groceries"], "1000"))
    assert response.status_code == 200, response.text


# --- Lines --------------------------------------------------------------------------------


def test_saving_amounts_saves_the_period(
    client: TestClient, user_headers: dict[str, str], cats: dict[str, int]
) -> None:
    # Recetario 4.1, step 1: a budget from payday (the 25th).
    _settings(client, user_headers, start_day=25)

    response = _replace(
        client,
        user_headers,
        "2026-11-25",
        _line(cats["rent"], "2000000", "fixed"),
        _line(cats["utilities"], "300000", "fixed"),
        _line(cats["vehicle"], "1200000", "fixed"),
        _line(cats["groceries"], "1000000"),
        _line(cats["restaurants"], "400000", rollover=True),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["starts_on"], body["ends_on"]) == ("2026-11-25", "2026-12-24")
    assert (body["is_saved"], body["inherited_from"]) == (True, None)
    assert body["lines"][0] == {
        "category_id": cats["rent"],
        "amount": "2000000",
        "behavior": "fixed",
        "rollover": False,
    }
    assert body["lines"][4]["rollover"] is True
    assert sum(int(line["amount"]) for line in body["lines"]) == 4_900_000


def test_replacing_lines_removes_the_missing_ones(
    client: TestClient, user_headers: dict[str, str], cats: dict[str, int]
) -> None:
    _replace(
        client,
        user_headers,
        "2026-11-01",
        _line(cats["rent"], "2000000", "fixed"),
        _line(cats["groceries"], "1000000"),
    )

    response = _replace(client, user_headers, "2026-11-01", _line(cats["groceries"], "1100000"))

    assert _amounts(response.json()) == {cats["groceries"]: "1100000"}


def test_the_first_edit_of_an_inherited_period_copies_its_lines(
    client: TestClient, user_headers: dict[str, str], cats: dict[str, int], app: FastAPI
) -> None:
    _replace(
        client,
        user_headers,
        "2026-11-01",
        _line(cats["rent"], "2000000", "fixed"),
        _line(cats["groceries"], "1000000"),
    )

    response = client.put(
        f"/v1/budgets/2027-01-01/lines/{cats['groceries']}",
        json={"amount": "1200000"},
        headers=user_headers,
    )

    assert response.status_code == 200, response.text
    january = response.json()
    assert (january["starts_on"], january["ends_on"], january["is_saved"]) == (
        "2027-01-01",
        "2027-01-31",
        True,
    )
    assert _amounts(january) == {cats["rent"]: "2000000", cats["groceries"]: "1200000"}
    # The edited line keeps its behavior; December stays inherited (nothing saved).
    assert january["lines"][1]["behavior"] == "variable"
    assert _count(app, BudgetPeriodModel) == 2
    assert _count(app, BudgetLineModel) == 4


def test_a_single_line_can_be_created_and_changed(
    client: TestClient, user_headers: dict[str, str], cats: dict[str, int]
) -> None:
    url = f"/v1/budgets/2026-11-01/lines/{cats['gifts']}"

    created = client.put(url, json={"amount": "150000"}, headers=user_headers)
    changed = client.put(
        url, json={"amount": "200000", "behavior": "fixed", "rollover": True}, headers=user_headers
    )
    amount_only = client.put(url, json={"amount": "250000"}, headers=user_headers)

    assert created.json()["lines"] == [
        {
            "category_id": cats["gifts"],
            "amount": "150000",
            "behavior": "variable",
            "rollover": False,
        }
    ]
    assert changed.json()["lines"][0]["behavior"] == "fixed"
    assert amount_only.json()["lines"] == [
        {"category_id": cats["gifts"], "amount": "250000", "behavior": "fixed", "rollover": True}
    ]


def test_deleting_a_line_of_an_inherited_period_saves_the_others(
    client: TestClient, user_headers: dict[str, str], cats: dict[str, int], app: FastAPI
) -> None:
    _replace(
        client,
        user_headers,
        "2026-11-01",
        _line(cats["rent"], "2000000", "fixed"),
        _line(cats["groceries"], "1000000"),
    )

    response = client.delete(f"/v1/budgets/2026-12-01/lines/{cats['rent']}", headers=user_headers)
    missing = client.delete(f"/v1/budgets/2026-12-01/lines/{cats['rent']}", headers=user_headers)

    assert response.status_code == 204, response.text
    assert missing.status_code == 404
    assert _count(app, BudgetPeriodModel) == 2
    assert _count(app, BudgetLineModel) == 3


def test_writes_need_the_start_of_a_period(
    client: TestClient, user_headers: dict[str, str], cats: dict[str, int]
) -> None:
    replaced = _replace(client, user_headers, "2026-11-10", _line(cats["groceries"], "1000"))
    single = client.put(
        f"/v1/budgets/2026-11-10/lines/{cats['groceries']}",
        json={"amount": "1000"},
        headers=user_headers,
    )

    assert replaced.status_code == 422
    assert "starts on 2026-11-01" in replaced.json()["error"]["message"]
    assert single.status_code == 422


def test_a_group_has_a_group_line_or_category_lines_never_both(
    client: TestClient, user_headers: dict[str, str], cats: dict[str, int]
) -> None:
    both = _replace(
        client,
        user_headers,
        "2026-11-01",
        _line(cats["food"], "1500000"),
        _line(cats["groceries"], "1000000"),
    )
    _replace(client, user_headers, "2026-11-01", _line(cats["food"], "1500000"))
    child = client.put(
        f"/v1/budgets/2026-11-01/lines/{cats['groceries']}",
        json={"amount": "1000"},
        headers=user_headers,
    )
    _replace(client, user_headers, "2026-11-01", _line(cats["groceries"], "1000000"))
    group = client.put(
        f"/v1/budgets/2026-11-01/lines/{cats['food']}",
        json={"amount": "1000"},
        headers=user_headers,
    )
    # Lines in other groups are fine.
    other_group = client.put(
        f"/v1/budgets/2026-11-01/lines/{cats['housing']}",
        json={"amount": "1000"},
        headers=user_headers,
    )

    assert both.status_code == 422, both.text
    assert child.status_code == 422, child.text
    assert group.status_code == 422, group.text
    assert other_group.status_code == 200, other_group.text


@pytest.mark.parametrize(
    ("category", "fields", "status"),
    [
        ("salary", {"amount": "1000"}, 422),
        ("groceries", {"amount": "0"}, 422),
        ("groceries", {"amount": "-5"}, 422),
        ("groceries", {"amount": "10.005"}, 422),
        ("groceries", {"amount": "abc"}, 422),
        ("groceries", {"amount": "1000", "behavior": "weekly"}, 422),
        ("groceries", {"amount": "1000", "note": "x"}, 422),
        (None, {"amount": "1000"}, 404),
    ],
)
def test_invalid_lines_are_rejected(
    client: TestClient,
    user_headers: dict[str, str],
    cats: dict[str, int],
    category: str | None,
    fields: dict[str, Any],
    status: int,
) -> None:
    payload = {"category_id": cats[category] if category else 999_999, **fields}

    response = client.put(
        "/v1/budgets/2026-11-01/lines", json={"lines": [payload]}, headers=user_headers
    )

    assert response.status_code == status, response.text


def test_a_category_has_one_line_per_period(
    client: TestClient, user_headers: dict[str, str], cats: dict[str, int]
) -> None:
    response = _replace(
        client,
        user_headers,
        "2026-11-01",
        _line(cats["groceries"], "1000"),
        _line(cats["groceries"], "2000"),
    )
    assert response.status_code == 422, response.text


def test_archived_categories_only_keep_existing_lines(
    client: TestClient, user_headers: dict[str, str], cats: dict[str, int]
) -> None:
    _replace(client, user_headers, "2026-11-01", _line(cats["groceries"], "1000000"))
    for name in ("groceries", "delivery"):
        archived = client.post(f"/v1/categories/{cats[name]}/archive", headers=user_headers)
        assert archived.status_code == 200, archived.text

    kept = _replace(client, user_headers, "2026-11-01", _line(cats["groceries"], "900000"))
    new = _replace(client, user_headers, "2026-11-01", _line(cats["delivery"], "100000"))

    assert kept.status_code == 200, kept.text
    assert new.status_code == 422, new.text


def test_budget_writes_need_a_session_and_reads_need_reports_read(
    client: TestClient, user_headers: dict[str, str], cats: dict[str, int]
) -> None:
    key = client.post(
        "/v1/api-keys",
        json={"name": "Reports", "scopes": ["reports:read", "transactions:write"]},
        headers=user_headers,
    ).json()["key"]
    other_key = client.post(
        "/v1/api-keys",
        json={"name": "Writer", "scopes": ["transactions:write"]},
        headers=user_headers,
    ).json()["key"]
    headers = bearer(key)

    assert client.get("/v1/budget-settings", headers=headers).status_code == 200
    assert client.get("/v1/budget-settings", headers=bearer(other_key)).status_code == 403
    attempts = [
        client.put(
            "/v1/budget-settings", json={"start_day": 1, "fixed_ramp_days": 10}, headers=headers
        ),
        _replace(client, headers, "2026-11-01", _line(cats["groceries"], "1000")),
        client.put(
            f"/v1/budgets/2026-11-01/lines/{cats['groceries']}",
            json={"amount": "1000"},
            headers=headers,
        ),
        client.delete(f"/v1/budgets/2026-11-01/lines/{cats['groceries']}", headers=headers),
    ]
    for response in attempts:
        assert response.status_code == 403, response.text


def test_other_users_categories_are_not_found(
    client: TestClient, user_headers: dict[str, str], create_user: UserFactory
) -> None:
    create_user("other@example.com")
    other = auth_headers(client, "other@example.com")
    foreign = category_id(client, other, "Alimentación", "Mercado")

    response = _replace(client, user_headers, "2026-11-01", _line(foreign, "1000"))

    assert response.status_code == 404, response.text


# --- Category integrity -------------------------------------------------------------------


def test_categories_with_budget_lines_cannot_be_deleted(
    client: TestClient, user_headers: dict[str, str], cats: dict[str, int]
) -> None:
    _replace(client, user_headers, "2026-11-01", _line(cats["gifts"], "100000"))

    response = client.delete(f"/v1/categories/{cats['gifts']}", headers=user_headers)

    assert response.status_code == 409, response.text
    assert "budget line" in response.json()["error"]["message"]
    assert client.post(f"/v1/categories/{cats['gifts']}/archive", headers=user_headers).is_success


def test_merging_categories_moves_lines_and_adds_up_amounts(
    client: TestClient, user_headers: dict[str, str], cats: dict[str, int], app: FastAPI
) -> None:
    _replace(
        client,
        user_headers,
        "2026-11-01",
        _line(cats["delivery"], "100000"),
        _line(cats["restaurants"], "400000", "fixed"),
    )
    _replace(client, user_headers, "2026-12-01", _line(cats["delivery"], "50000"))

    merged = client.post(
        f"/v1/categories/{cats['delivery']}/merge",
        json={"target_id": cats["restaurants"]},
        headers=user_headers,
    )

    assert merged.status_code == 200, merged.text
    # Amounts in minor units: the target keeps its behavior when both had a line.
    assert _saved_lines(app, "2026-11-01") == {cats["restaurants"]: (50_000_000, "fixed")}
    assert _saved_lines(app, "2026-12-01") == {cats["restaurants"]: (5_000_000, "variable")}


def test_merges_keep_one_kind_of_line_per_group(
    client: TestClient, user_headers: dict[str, str], cats: dict[str, int], app: FastAPI
) -> None:
    # A line on the group "Regalos y donaciones" merged into a category of "Alimentación",
    # which has a group line: the moved line folds into the group line.
    _replace(
        client,
        user_headers,
        "2026-11-01",
        _line(cats["gifts"], "120000"),
        _line(cats["food"], "1500000", "fixed"),
    )

    merged = client.post(
        f"/v1/categories/{cats['gifts']}/merge",
        json={"target_id": cats["groceries"]},
        headers=user_headers,
    )

    assert merged.status_code == 200, merged.text
    assert _saved_lines(app, "2026-11-01") == {cats["food"]: (162_000_000, "fixed")}


def test_saved_periods_never_overlap(
    client: TestClient, user_headers: dict[str, str], cats: dict[str, int], clock: FrozenClock
) -> None:
    _replace(client, user_headers, "2026-12-01", _line(cats["groceries"], "1000"))
    clock.advance(timedelta(days=-60))  # 2026-09-30
    _settings(client, user_headers, start_day=15)

    # With day 15, the period before the saved December is clipped at November 30.
    response = _replace(client, user_headers, "2026-11-15", _line(cats["groceries"], "2000"))

    assert response.status_code == 200, response.text
    assert response.json()["ends_on"] == "2026-11-30"
