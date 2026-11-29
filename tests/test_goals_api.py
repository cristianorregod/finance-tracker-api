from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.goals.domain import GoalState, goal_state, months_left, suggested_contribution
from tests.support import (
    FrozenClock,
    UserFactory,
    auth_headers,
    bearer,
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
    return {
        "bank": create_account(client, user_headers, name="Banco A", opening_balance="9000000")[
            "id"
        ],
        "savings": create_account(
            client, user_headers, name="Ahorro hijo", type="savings", opening_balance="3500000"
        )["id"],
        "visa": create_account(
            client, user_headers, name="Tarjeta Visa", type="credit_card", credit_limit="1000000"
        )["id"],
    }


def _create(client: TestClient, headers: dict[str, str], **fields: Any) -> Any:
    return client.post("/v1/goals", json=fields, headers=headers)


def _goal(client: TestClient, headers: dict[str, str], account: int, **fields: Any) -> dict:
    payload = {"name": "Meta", "account_id": account, "target_amount": "10000000", **fields}
    response = _create(client, headers, **payload)
    assert response.status_code == 201, response.text
    return response.json()


def _list(client: TestClient, headers: dict[str, str], **params: Any) -> dict[str, Any]:
    response = client.get("/v1/goals", params=params, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_recetario_4_4_goal_on_a_savings_account(
    client: TestClient,
    user_headers: dict[str, str],
    ids: dict[str, int],
    clock: FrozenClock,
) -> None:
    # Step 1: 3,500,000 saved on 29 Nov 2026; 10,000,000 by 31 Dec 2027.
    created = _goal(
        client,
        user_headers,
        ids["savings"],
        name="Universidad",
        target_date="2027-12-31",
    )

    assert created == {
        "id": created["id"],
        "name": "Universidad",
        "account_id": ids["savings"],
        "account_name": "Ahorro hijo",
        "currency": "COP",
        "target_amount": "10000000",
        "target_date": "2027-12-31",
        "is_archived": False,
        "saved": "3500000",
        "progress_percent": 35,
        "remaining": "6500000",
        "months_left": 13,
        "suggested_monthly": "500000",
        "contributed_this_period": "0",
        "status": "in_progress",
    }

    # Step 2: 1 Dec, Banco A → Ahorro hijo 500,000.
    clock.advance(days=2)
    headers = auth_headers(client, "user@example.com")
    create_transaction(
        client,
        headers,
        kind="transfer",
        from_account_id=ids["bank"],
        to_account_id=ids["savings"],
        amount="500000",
        occurred_on="2026-12-01",
    )
    report = _list(client, headers)
    goal = report["goals"][0]
    assert (goal["progress_percent"], goal["contributed_this_period"]) == (40, "500000")
    assert (goal["months_left"], goal["suggested_monthly"]) == (12, "500000")
    assert report["period"] == {"starts_on": "2026-12-01", "ends_on": "2026-12-31"}
    assert (report["currency"], report["total_saved"]) == ("COP", "4000000")

    # Step 3: "Conciliar saldo" with 20,000 of yield: saved goes up, it is no contribution.
    create_transaction(
        client,
        headers,
        kind="adjustment",
        account_id=ids["savings"],
        amount="20000",
        description="Conciliación",
        occurred_on="2026-12-01",
    )
    goal = _list(client, headers)["goals"][0]
    assert (goal["saved"], goal["contributed_this_period"]) == ("4020000", "500000")
    flow = client.get(
        "/v1/reports/cash-flow", params={"from": "2026-12-01", "to": "2026-12-31"}, headers=headers
    ).json()
    assert flow["income"] == "0"


@pytest.mark.parametrize(
    ("saved", "target", "target_date", "expected"),
    [
        (100, 100, None, GoalState.REACHED),
        (150, 100, "2026-01-01", GoalState.REACHED),
        (99, 100, "2026-11-28", GoalState.OVERDUE),
        (99, 100, "2026-11-29", GoalState.IN_PROGRESS),
        (0, 100, None, GoalState.IN_PROGRESS),
    ],
)
def test_goal_states(saved: int, target: int, target_date: str | None, expected: GoalState) -> None:
    deadline = datetime.fromisoformat(target_date).date() if target_date else None
    assert goal_state(saved, target, deadline, TODAY.date()) is expected


def test_the_suggestion_rounds_up_to_a_whole_unit() -> None:
    # 1,000,001.00 over 3 months is 333,333.67: suggested 333,334.
    assert suggested_contribution(100_000_100, 3, 100) == 33_333_400
    assert suggested_contribution(600, 3, 100) == 200
    assert suggested_contribution(0, 3, 100) == 0
    assert suggested_contribution(-5, 3, 100) == 0
    # Past or current months count as one month left.
    assert months_left(TODAY.date(), TODAY.date().replace(day=1)) == 1
    assert months_left(TODAY.date(), TODAY.date().replace(year=2025)) == 1


def test_reached_and_overdue_goals(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    reached = _goal(client, user_headers, ids["savings"], target_amount="3000000")
    overdue = _goal(client, user_headers, ids["bank"], target_date="2026-10-31")

    assert (reached["status"], reached["progress_percent"], reached["remaining"]) == (
        "reached",
        100,
        "0",
    )
    assert (reached["months_left"], reached["suggested_monthly"]) == (None, None)
    assert overdue["status"] == "overdue"
    # 10,000,000 − 9,000,000, all of it now.
    assert (overdue["months_left"], overdue["suggested_monthly"]) == (1, "1000000")


def test_goals_can_be_changed_archived_and_deleted(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    goal = _goal(client, user_headers, ids["savings"], target_date="2027-12-31")

    changed = client.patch(
        f"/v1/goals/{goal['id']}",
        json={"name": "Estudio", "target_amount": "7000000", "target_date": None},
        headers=user_headers,
    )
    archived = client.post(f"/v1/goals/{goal['id']}/archive", headers=user_headers)
    replacement = _create(
        client, user_headers, name="Nueva", account_id=ids["savings"], target_amount="1000"
    )

    assert changed.status_code == 200, changed.text
    assert (changed.json()["name"], changed.json()["target_amount"]) == ("Estudio", "7000000")
    assert (changed.json()["progress_percent"], changed.json()["suggested_monthly"]) == (50, None)
    assert archived.json()["is_archived"] is True
    # Archiving frees the account for a new goal.
    assert replacement.status_code == 201, replacement.text
    assert [item["name"] for item in _list(client, user_headers)["goals"]] == ["Nueva"]
    assert len(_list(client, user_headers, include_archived=True)["goals"]) == 2
    assert client.delete(f"/v1/goals/{goal['id']}", headers=user_headers).status_code == 204
    assert client.patch(
        f"/v1/goals/{goal['id']}", json={"name": "x"}, headers=user_headers
    ).status_code == (404)


@pytest.mark.parametrize(
    ("fields", "status"),
    [
        ({"account": "visa"}, 422),
        ({"target_amount": "0"}, 422),
        ({"target_amount": "1.001"}, 422),
        ({"name": "  "}, 422),
        ({"name": "x" * 61}, 422),
        ({"color": "blue"}, 422),
        ({"account": None}, 404),
    ],
)
def test_invalid_goals_are_rejected(
    client: TestClient,
    user_headers: dict[str, str],
    ids: dict[str, int],
    fields: dict[str, Any],
    status: int,
) -> None:
    account = fields.pop("account", "savings")
    payload = {
        "name": "Meta",
        "account_id": ids[account] if account else 999_999,
        "target_amount": "1000",
        **fields,
    }

    assert _create(client, user_headers, **payload).status_code == status


def test_an_account_has_one_active_goal(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    _goal(client, user_headers, ids["savings"])
    other = _goal(client, user_headers, ids["bank"])

    second = _create(
        client, user_headers, name="Otra", account_id=ids["savings"], target_amount="1000"
    )
    moved = client.patch(
        f"/v1/goals/{other['id']}", json={"account_id": ids["savings"]}, headers=user_headers
    )

    assert second.status_code == 409, second.text
    assert moved.status_code == 409, moved.text


def test_archived_accounts_take_no_new_goals(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int]
) -> None:
    client.post(f"/v1/accounts/{ids['savings']}/archive", headers=user_headers)

    response = _create(
        client, user_headers, name="Meta", account_id=ids["savings"], target_amount="1000"
    )

    assert response.status_code == 422, response.text


def test_accounts_with_goals_cannot_be_deleted(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    empty = create_account(client, user_headers, name="Vacía", type="savings")["id"]
    _goal(client, user_headers, empty)

    response = client.delete(f"/v1/accounts/{empty}", headers=user_headers)

    assert response.status_code == 409, response.text
    assert "goal" in response.json()["error"]["message"]


def test_goals_scopes_and_isolation(
    client: TestClient, user_headers: dict[str, str], ids: dict[str, int], create_user: UserFactory
) -> None:
    goal = _goal(client, user_headers, ids["savings"])

    def key(*scopes: str) -> dict[str, str]:
        created = client.post(
            "/v1/api-keys", json={"name": "Key", "scopes": list(scopes)}, headers=user_headers
        )
        return bearer(created.json()["key"])

    reader = key("reports:read", "transactions:write")
    assert client.get("/v1/goals", headers=reader).status_code == 200
    assert client.get("/v1/goals", headers=key("accounts:read")).status_code == 403
    writes = [
        _create(client, reader, name="x", account_id=ids["bank"], target_amount="1"),
        client.patch(f"/v1/goals/{goal['id']}", json={"name": "x"}, headers=reader),
        client.post(f"/v1/goals/{goal['id']}/archive", headers=reader),
        client.delete(f"/v1/goals/{goal['id']}", headers=reader),
    ]
    assert [response.status_code for response in writes] == [403, 403, 403, 403]

    create_user("other@example.com")
    other = auth_headers(client, "other@example.com")
    assert client.get("/v1/goals", headers=other).json()["goals"] == []
    assert client.delete(f"/v1/goals/{goal['id']}", headers=other).status_code == 404
    foreign = _create(client, other, name="x", account_id=ids["savings"], target_amount="1")
    assert foreign.status_code == 404
