from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.accounts.domain import AccountKind, AccountType, kind_of
from tests.support import UserFactory, auth_headers

CHECKING = {"name": "Checking", "type": "checking", "currency": "COP"}
VISA = {
    "name": "Visa",
    "type": "credit_card",
    "currency": "COP",
    "institution": "Test Bank",
    "credit_limit": "5000000.00",
    "statement_day": 25,
    "payment_due_day": 10,
}


def _create(client: TestClient, headers: dict[str, str], **fields: Any) -> dict[str, Any]:
    response = client.post("/v1/accounts", json=fields, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


@pytest.fixture
def other_headers(client: TestClient, create_user: UserFactory) -> dict[str, str]:
    create_user("other@example.com")
    return auth_headers(client, "other@example.com")


def test_kind_is_derived_from_the_type() -> None:
    assert kind_of(AccountType.CREDIT_CARD) is AccountKind.LIABILITY
    for account_type in AccountType:
        if account_type is not AccountType.CREDIT_CARD:
            assert kind_of(account_type) is AccountKind.ASSET


def test_create_asset_account(client: TestClient, user_headers: dict[str, str]) -> None:
    body = _create(client, user_headers, **CHECKING, institution="  Test Bank ", color="#00AA00")

    assert body == {
        "id": body["id"],
        "name": "Checking",
        "type": "checking",
        "kind": "asset",
        "currency": "COP",
        "institution": "Test Bank",
        "icon": None,
        "color": "#00AA00",
        "include_in_net_worth": True,
        "is_archived": False,
        "sort_order": 0,
        "credit_limit": None,
        "statement_day": None,
        "payment_due_day": None,
        "aliases": [],
        "balance": "0",
        "balance_base": "0",
        "available_credit": None,
    }


def test_create_credit_card(client: TestClient, user_headers: dict[str, str]) -> None:
    body = _create(client, user_headers, **VISA)

    assert body["kind"] == "liability"
    assert body["credit_limit"] == "5000000"
    assert (body["balance"], body["available_credit"]) == ("0", "5000000")
    assert (body["statement_day"], body["payment_due_day"]) == (25, 10)


def test_create_fund(client: TestClient, user_headers: dict[str, str]) -> None:
    body = _create(
        client,
        user_headers,
        name="Fondo Viaje",
        type="fund",
        currency="COP",
        institution="Banco A",
        opening_balance="250000",
    )

    assert (body["type"], body["kind"]) == ("fund", "asset")
    assert (body["balance"], body["available_credit"]) == ("250000", None)
    listed = client.get("/v1/accounts", headers=user_headers).json()
    assert [(item["name"], item["type"]) for item in listed] == [("Fondo Viaje", "fund")]


def test_card_fields_are_rejected_on_funds(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    response = client.post(
        "/v1/accounts",
        json={"name": "Fondo", "type": "fund", "currency": "COP", "credit_limit": "100"},
        headers=user_headers,
    )

    assert response.status_code == 422
    assert "only allowed on credit_card" in response.json()["error"]["message"]


def test_usd_account_keeps_cents(client: TestClient, user_headers: dict[str, str]) -> None:
    body = _create(
        client,
        user_headers,
        name="USD Card",
        type="credit_card",
        currency="usd",
        credit_limit="1500.5",
    )

    assert (body["currency"], body["credit_limit"]) == ("USD", "1500.50")


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({**CHECKING, "credit_limit": "100"}, "only allowed on credit_card"),
        ({**CHECKING, "statement_day": 5}, "only allowed on credit_card"),
        ({**CHECKING, "currency": "EUR"}, "Unsupported currency"),
        ({**CHECKING, "name": "   "}, "Name must be between 1 and 60"),
        ({**CHECKING, "name": "x" * 61}, "Name must be between 1 and 60"),
        ({**VISA, "credit_limit": "0"}, "greater than zero"),
        ({**VISA, "credit_limit": "10.001"}, "at most 2 decimal places"),
        ({**VISA, "credit_limit": "1e6"}, "decimal string"),
    ],
)
def test_invalid_accounts_are_rejected(
    client: TestClient, user_headers: dict[str, str], fields: dict[str, Any], message: str
) -> None:
    response = client.post("/v1/accounts", json=fields, headers=user_headers)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert message in response.json()["error"]["message"]


@pytest.mark.parametrize(
    "fields",
    [
        {**VISA, "credit_limit": 5000000},
        {**VISA, "statement_day": 32},
        {**CHECKING, "type": "loan"},
        {**CHECKING, "sort_order": -1},
    ],
)
def test_malformed_requests_are_rejected(
    client: TestClient, user_headers: dict[str, str], fields: dict[str, Any]
) -> None:
    response = client.post("/v1/accounts", json=fields, headers=user_headers)

    assert response.status_code == 422


def test_names_are_unique_per_user_ignoring_case(
    client: TestClient, user_headers: dict[str, str], other_headers: dict[str, str]
) -> None:
    _create(client, user_headers, **{**CHECKING, "name": "Ahorro Ñandú"})

    duplicate = client.post(
        "/v1/accounts", json={**CHECKING, "name": "  AHORRO ñANDÚ "}, headers=user_headers
    )
    other_user = client.post(
        "/v1/accounts", json={**CHECKING, "name": "Ahorro Ñandú"}, headers=other_headers
    )

    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "conflict"
    assert other_user.status_code == 201


def test_list_orders_by_sort_order_then_name_and_hides_archived(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    _create(client, user_headers, name="cash", type="cash", currency="COP", sort_order=1)
    _create(client, user_headers, name="Bank", type="savings", currency="COP", sort_order=1)
    _create(client, user_headers, name="Wallet", type="digital_wallet", currency="USD")
    late = _create(
        client, user_headers, name="Archive me", type="investment", currency="USD", sort_order=5
    )
    client.post(f"/v1/accounts/{late['id']}/archive", headers=user_headers)

    active = client.get("/v1/accounts", headers=user_headers).json()
    everything = client.get(
        "/v1/accounts", params={"include_archived": "true"}, headers=user_headers
    ).json()

    assert [account["name"] for account in active] == ["Wallet", "Bank", "cash"]
    assert [account["name"] for account in everything] == ["Wallet", "Bank", "cash", "Archive me"]


def test_read_account(client: TestClient, user_headers: dict[str, str]) -> None:
    created = _create(client, user_headers, **CHECKING)

    response = client.get(f"/v1/accounts/{created['id']}", headers=user_headers)

    assert response.status_code == 200
    assert response.json() == created


def test_patch_updates_only_the_given_fields(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    created = _create(client, user_headers, **CHECKING, institution="Test Bank")

    response = client.patch(
        f"/v1/accounts/{created['id']}",
        json={"name": "Main checking", "icon": "bank", "include_in_net_worth": False},
        headers=user_headers,
    )

    assert response.status_code == 200
    body = response.json()
    assert (body["name"], body["icon"], body["include_in_net_worth"]) == (
        "Main checking",
        "bank",
        False,
    )
    assert body["institution"] == "Test Bank"


def test_patch_null_clears_optional_fields_but_not_required_ones(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    created = _create(client, user_headers, **CHECKING, institution="Test Bank")
    url = f"/v1/accounts/{created['id']}"

    cleared = client.patch(url, json={"institution": None}, headers=user_headers)
    rejected = client.patch(url, json={"name": None}, headers=user_headers)

    assert cleared.json()["institution"] is None
    assert rejected.status_code == 422


def test_patch_rejects_a_duplicate_name(client: TestClient, user_headers: dict[str, str]) -> None:
    _create(client, user_headers, **CHECKING)
    visa = _create(client, user_headers, **VISA)

    response = client.patch(
        f"/v1/accounts/{visa['id']}", json={"name": "checking"}, headers=user_headers
    )
    same_name = client.patch(
        f"/v1/accounts/{visa['id']}", json={"name": "VISA"}, headers=user_headers
    )

    assert response.status_code == 409
    assert same_name.status_code == 200
    assert same_name.json()["name"] == "VISA"


def test_changing_the_type_revalidates_credit_card_fields(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    visa = _create(client, user_headers, **VISA)
    url = f"/v1/accounts/{visa['id']}"

    rejected = client.patch(url, json={"type": "checking"}, headers=user_headers)
    accepted = client.patch(
        url,
        json={
            "type": "checking",
            "credit_limit": None,
            "statement_day": None,
            "payment_due_day": None,
        },
        headers=user_headers,
    )

    assert rejected.status_code == 422
    assert accepted.status_code == 200
    assert accepted.json()["kind"] == "asset"


def test_currency_can_change_while_the_account_has_no_movements(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    created = _create(client, user_headers, **CHECKING)

    response = client.patch(
        f"/v1/accounts/{created['id']}", json={"currency": "USD"}, headers=user_headers
    )

    assert response.status_code == 200
    assert response.json()["currency"] == "USD"


def test_currency_is_immutable_once_the_account_has_movements(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    created = _create(client, user_headers, **CHECKING, opening_balance="100000")
    url = f"/v1/accounts/{created['id']}"

    currency_change = client.patch(url, json={"currency": "USD"}, headers=user_headers)
    rename = client.patch(url, json={"name": "Renamed"}, headers=user_headers)
    delete = client.delete(url, headers=user_headers)

    assert currency_change.status_code == 409
    assert "currency" in currency_change.json()["error"]["message"]
    assert rename.status_code == 200
    assert delete.status_code == 409
    assert "archive it instead" in delete.json()["error"]["message"]


def test_opening_balance_is_recorded_as_an_adjustment(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    card = _create(client, user_headers, **VISA, opening_balance="-1250000.50")

    page = client.get(
        "/v1/transactions", params={"account_id": card["id"]}, headers=user_headers
    ).json()

    (adjustment,) = page["items"]
    assert adjustment["kind"] == "adjustment"
    assert adjustment["description"] == "Saldo inicial"
    assert adjustment["occurred_on"] == "2026-01-15"  # today in America/Bogota (frozen clock)
    assert adjustment["entries"] == [
        {
            "account_id": card["id"],
            "currency": "COP",
            "amount": "-1250000.50",
            "amount_base": "-1250000.50",
        }
    ]


def test_zero_opening_balance_records_nothing(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    created = _create(client, user_headers, **CHECKING, opening_balance="0")

    page = client.get(
        "/v1/transactions", params={"account_id": created["id"]}, headers=user_headers
    ).json()

    assert page["items"] == []
    assert client.delete(f"/v1/accounts/{created['id']}", headers=user_headers).status_code == 204


def test_invalid_opening_balance_creates_no_account(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    response = client.post(
        "/v1/accounts", json={**CHECKING, "opening_balance": "1.234"}, headers=user_headers
    )

    assert response.status_code == 422
    assert client.get("/v1/accounts", headers=user_headers).json() == []


def test_usd_opening_balance_needs_an_exchange_rate(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    response = client.post(
        "/v1/accounts",
        json={
            "name": "USD Wallet",
            "type": "digital_wallet",
            "currency": "USD",
            "opening_balance": "10",
        },
        headers=user_headers,
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "exchange_rate_missing"
    assert client.get("/v1/accounts", headers=user_headers).json() == []


def test_archive_and_unarchive(client: TestClient, user_headers: dict[str, str]) -> None:
    created = _create(client, user_headers, **CHECKING)
    url = f"/v1/accounts/{created['id']}"

    archived = client.post(f"{url}/archive", headers=user_headers)
    archived_again = client.post(f"{url}/archive", headers=user_headers)
    restored = client.post(f"{url}/unarchive", headers=user_headers)

    assert archived.status_code == archived_again.status_code == 200
    assert archived.json()["is_archived"] is True
    assert archived_again.json()["is_archived"] is True
    assert restored.json()["is_archived"] is False


def test_delete_account_without_movements(client: TestClient, user_headers: dict[str, str]) -> None:
    created = _create(client, user_headers, **CHECKING)
    url = f"/v1/accounts/{created['id']}"

    deleted = client.delete(url, headers=user_headers)

    assert deleted.status_code == 204
    assert client.get(url, headers=user_headers).status_code == 404


def test_other_users_accounts_are_not_found(
    client: TestClient, user_headers: dict[str, str], other_headers: dict[str, str]
) -> None:
    created = _create(client, user_headers, **CHECKING)
    url = f"/v1/accounts/{created['id']}"

    responses = [
        client.get(url, headers=other_headers),
        client.patch(url, json={"name": "Mine"}, headers=other_headers),
        client.post(f"{url}/archive", headers=other_headers),
        client.post(f"{url}/unarchive", headers=other_headers),
        client.delete(url, headers=other_headers),
    ]

    for response in responses:
        assert response.status_code == 404
        assert response.json() == {"error": {"code": "not_found", "message": "Account not found"}}
    assert client.get("/v1/accounts", headers=other_headers).json() == []
    assert client.get(url, headers=user_headers).json()["name"] == "Checking"


def test_out_of_range_ids_are_rejected(client: TestClient, user_headers: dict[str, str]) -> None:
    assert client.get(f"/v1/accounts/{2**63}", headers=user_headers).status_code == 422
    assert client.get("/v1/accounts/0", headers=user_headers).status_code == 422


def test_accounts_require_authentication(client: TestClient) -> None:
    assert client.get("/v1/accounts").status_code == 401
    assert client.post("/v1/accounts", json=CHECKING).status_code == 401


def test_aliases_are_normalized_and_deduplicated(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    body = _create(
        client,
        user_headers,
        **VISA,
        aliases=["  VISA ", "Débito-1234.", "visa", "", "Banco  A"],
    )

    assert body["aliases"] == ["visa", "debito 1234", "banco a"]
    assert client.get(f"/v1/accounts/{body['id']}", headers=user_headers).json()["aliases"] == [
        "visa",
        "debito 1234",
        "banco a",
    ]


def test_patch_replaces_or_clears_the_aliases(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    account = _create(client, user_headers, **CHECKING, aliases=["bdb"])
    url = f"/v1/accounts/{account['id']}"

    renamed = client.patch(url, json={"name": "Banco A"}, headers=user_headers).json()
    assert renamed["aliases"] == ["bdb"]
    replaced = client.patch(url, json={"aliases": ["Nómina"]}, headers=user_headers).json()
    assert replaced["aliases"] == ["nomina"]
    cleared = client.patch(url, json={"aliases": []}, headers=user_headers).json()
    assert cleared["aliases"] == []
    assert client.patch(url, json={"aliases": None}, headers=user_headers).status_code == 422


def test_an_alias_belongs_to_one_account(client: TestClient, user_headers: dict[str, str]) -> None:
    card = _create(client, user_headers, **VISA, aliases=["visa"])
    checking = _create(client, user_headers, **CHECKING)
    client.post(f"/v1/accounts/{card['id']}/archive", headers=user_headers)

    response = client.post(
        "/v1/accounts",
        json={"name": "Other", "type": "cash", "currency": "COP", "aliases": ["VISA"]},
        headers=user_headers,
    )
    assert response.status_code == 409
    assert response.json()["error"]["message"] == "Alias 'visa' is already used by account 'Visa'"
    patched = client.patch(
        f"/v1/accounts/{checking['id']}", json={"aliases": ["Visa"]}, headers=user_headers
    )
    assert patched.status_code == 409
    # The account itself can keep its aliases while editing other fields.
    assert (
        client.patch(
            f"/v1/accounts/{card['id']}", json={"aliases": ["visa", "vs"]}, headers=user_headers
        ).status_code
        == 200
    )


def test_aliases_are_independent_per_user(
    client: TestClient, user_headers: dict[str, str], other_headers: dict[str, str]
) -> None:
    _create(client, user_headers, **VISA, aliases=["visa"])

    assert _create(client, other_headers, **VISA, aliases=["visa"])["aliases"] == ["visa"]


@pytest.mark.parametrize(
    ("aliases", "message"),
    [
        (["x" * 41], "Aliases must be at most 40 characters"),
        (["123"], "A numeric alias needs at least 4 digits, or it would be read as an amount"),
        ([f"alias {n}" for n in range(11)], "An account can have at most 10 aliases"),
    ],
)
def test_invalid_aliases_are_rejected(
    client: TestClient, user_headers: dict[str, str], aliases: list[str], message: str
) -> None:
    response = client.post(
        "/v1/accounts", json={**CHECKING, "aliases": aliases}, headers=user_headers
    )

    assert response.status_code == 422
    assert response.json()["error"]["message"] == message
