import io
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import cli
from app.categories.defaults import DEFAULT_CATEGORY_TREE
from app.categories.domain import CategoryKind
from app.categories.infrastructure import SqlAlchemyCategoryRepository
from app.core.config import Settings
from app.identity.domain import Role
from app.identity.infrastructure import SqlAlchemyUserRepository
from tests.support import (
    FrozenClock,
    UserFactory,
    auth_headers,
    create_account,
    create_transaction,
)

DEFAULT_GROUPS = [
    "Ingresos",
    "Vivienda",
    "Alimentación",
    "Transporte",
    "Salud",
    "Educación",
    "Familia e hijos",
    "Personal",
    "Entretenimiento",
    "Regalos y donaciones",
    "Créditos",
    "Costos financieros",
    "Impuestos",
    "Otros gastos",
]


def _tree(
    client: TestClient, headers: dict[str, str], *, include_archived: bool = False
) -> list[dict[str, Any]]:
    response = client.get(
        "/v1/categories", params={"include_archived": include_archived}, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()


def _group(tree: list[dict[str, Any]], name: str) -> dict[str, Any]:
    return next(group for group in tree if group["name"] == name)


def _child(group: dict[str, Any], name: str) -> dict[str, Any]:
    return next(child for child in group["children"] if child["name"] == name)


def _create(client: TestClient, headers: dict[str, str], **fields: Any) -> dict[str, Any]:
    response = client.post("/v1/categories", json=fields, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


@pytest.fixture
def other_headers(client: TestClient, create_user: UserFactory) -> dict[str, str]:
    create_user("other@example.com")
    return auth_headers(client, "other@example.com")


@pytest.fixture
def tree(client: TestClient, user_headers: dict[str, str]) -> list[dict[str, Any]]:
    return _tree(client, user_headers)


# --- Default tree -------------------------------------------------------------------------


def test_default_tree_follows_the_design() -> None:
    assert [group.name for group in DEFAULT_CATEGORY_TREE] == DEFAULT_GROUPS
    assert sum(len(group.children) for group in DEFAULT_CATEGORY_TREE) == 42
    income = [group.name for group in DEFAULT_CATEGORY_TREE if group.kind is CategoryKind.INCOME]
    assert income == ["Ingresos"]


def test_new_users_start_with_the_default_tree(tree: list[dict[str, Any]]) -> None:
    assert [group["name"] for group in tree] == DEFAULT_GROUPS
    income = _group(tree, "Ingresos")
    assert income["kind"] == "income"
    assert [child["name"] for child in income["children"]] == [
        "Salario",
        "Honorarios",
        "Rendimientos",
        "Ventas",
        "Regalos recibidos",
        "Otros ingresos",
    ]
    credits = _group(tree, "Créditos")
    assert credits["kind"] == "expense"
    assert [child["name"] for child in credits["children"]] == [
        "Vehículo",
        "Libre inversión",
        "Vivienda",
        "Otros créditos",
    ]
    assert {child["kind"] for child in credits["children"]} == {"expense"}
    assert {child["parent_id"] for child in credits["children"]} == {credits["id"]}
    assert _group(tree, "Impuestos")["children"] == []


def test_admin_created_users_get_the_default_tree(
    client: TestClient, admin_headers: dict[str, str]
) -> None:
    payload = {"email": "new@example.com", "name": "New", "password": "a-strong-password"}
    assert client.post("/v1/users", json=payload, headers=admin_headers).status_code == 201

    headers = auth_headers(client, "new@example.com", "a-strong-password")

    assert [group["name"] for group in _tree(client, headers)] == DEFAULT_GROUPS


def test_cli_created_users_get_the_default_tree(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("cli-password-123\n"))

    exit_code = cli.main(
        ["create-user", "--email", "cli@example.com", "--name", "Cli", "--password-stdin"],
        settings=settings,
    )

    assert exit_code == 0
    headers = auth_headers(client, "cli@example.com", "cli-password-123")
    assert [group["name"] for group in _tree(client, headers)] == DEFAULT_GROUPS


def test_cli_seeds_defaults_only_for_users_without_categories(
    app: FastAPI,
    client: TestClient,
    settings: Settings,
    clock: FrozenClock,
    create_user: UserFactory,
    capsys: pytest.CaptureFixture[str],
) -> None:
    create_user("seeded@example.com")
    with app.state.session_factory() as session:
        legacy = SqlAlchemyUserRepository(session).add(
            email="legacy@example.com",
            name="Legacy",
            password_hash="not-a-real-hash",
            role=Role.USER,
            timezone="America/Bogota",
            base_currency="COP",
            now=clock.now(),
        )
        session.commit()

    first_run = cli.main(["categories", "seed-defaults"], settings=settings)
    first_output = capsys.readouterr().out
    second_run = cli.main(["categories", "seed-defaults"], settings=settings)
    second_output = capsys.readouterr().out

    assert first_run == second_run == 0
    assert "for 1 of 2 users" in first_output
    assert "for 0 of 2 users" in second_output
    with app.state.session_factory() as session:
        categories = SqlAlchemyCategoryRepository(session).list_for_user(legacy.id)
    assert len(categories) == len(DEFAULT_GROUPS) + 42


# --- Create -------------------------------------------------------------------------------


def test_create_group_and_category(client: TestClient, user_headers: dict[str, str]) -> None:
    group = _create(client, user_headers, name="Mascotas", kind="expense", icon="paw")
    child = _create(client, user_headers, name="Veterinario", parent_id=group["id"])

    assert group == {
        "id": group["id"],
        "parent_id": None,
        "name": "Mascotas",
        "kind": "expense",
        "icon": "paw",
        "color": None,
        "sort_order": 0,
        "is_archived": False,
    }
    assert (child["parent_id"], child["kind"]) == (group["id"], "expense")
    created = _group(_tree(client, user_headers), "Mascotas")
    assert [item["name"] for item in created["children"]] == ["Veterinario"]


def test_create_validations(
    client: TestClient, user_headers: dict[str, str], tree: list[dict[str, Any]]
) -> None:
    income_id = _group(tree, "Ingresos")["id"]
    salary_id = _child(_group(tree, "Ingresos"), "Salario")["id"]
    cases = [
        ({"name": "No kind"}, 422, "kind is required"),
        ({"name": "Wrong kind", "parent_id": income_id, "kind": "expense"}, 422, "same kind"),
        ({"name": "Too deep", "parent_id": salary_id}, 422, "one level deep"),
        ({"name": "Missing", "parent_id": 999_999}, 404, "Parent category not found"),
        ({"name": "  ", "kind": "expense"}, 422, "Name must be between 1 and 60"),
    ]

    for fields, status_code, message in cases:
        response = client.post("/v1/categories", json=fields, headers=user_headers)
        assert response.status_code == status_code, fields
        assert message in response.json()["error"]["message"]


def test_names_are_unique_among_siblings_ignoring_case(
    client: TestClient, user_headers: dict[str, str], tree: list[dict[str, Any]]
) -> None:
    food_id = _group(tree, "Alimentación")["id"]

    duplicate_child = client.post(
        "/v1/categories", json={"name": " MERCADO ", "parent_id": food_id}, headers=user_headers
    )
    duplicate_group = client.post(
        "/v1/categories", json={"name": "ingresos", "kind": "income"}, headers=user_headers
    )
    other_group = client.post(
        "/v1/categories",
        json={"name": "Mercado", "parent_id": _group(tree, "Vivienda")["id"]},
        headers=user_headers,
    )

    assert duplicate_child.status_code == duplicate_group.status_code == 409
    assert other_group.status_code == 201


def test_cannot_add_categories_to_another_users_group(
    client: TestClient, user_headers: dict[str, str], other_headers: dict[str, str]
) -> None:
    other_group_id = _group(_tree(client, other_headers), "Vivienda")["id"]

    response = client.post(
        "/v1/categories",
        json={"name": "Intruder", "parent_id": other_group_id},
        headers=user_headers,
    )

    assert response.status_code == 404


# --- Update -------------------------------------------------------------------------------


def test_patch_renames_and_moves_categories(
    client: TestClient, user_headers: dict[str, str], tree: list[dict[str, Any]]
) -> None:
    gym = _child(_group(tree, "Personal"), "Gimnasio")
    health_id = _group(tree, "Salud")["id"]

    response = client.patch(
        f"/v1/categories/{gym['id']}",
        json={"name": "Gimnasio y deporte", "parent_id": health_id, "sort_order": 9},
        headers=user_headers,
    )

    assert response.status_code == 200
    assert (response.json()["name"], response.json()["parent_id"]) == (
        "Gimnasio y deporte",
        health_id,
    )
    moved = _child(_group(_tree(client, user_headers), "Salud"), "Gimnasio y deporte")
    assert moved["sort_order"] == 9


def test_patch_turns_a_category_into_a_group(
    client: TestClient, user_headers: dict[str, str], tree: list[dict[str, Any]]
) -> None:
    trips = _child(_group(tree, "Entretenimiento"), "Viajes")

    response = client.patch(
        f"/v1/categories/{trips['id']}", json={"parent_id": None}, headers=user_headers
    )

    assert response.status_code == 200
    assert response.json()["parent_id"] is None
    assert _group(_tree(client, user_headers), "Viajes")["kind"] == "expense"


def test_patch_validations(
    client: TestClient, user_headers: dict[str, str], tree: list[dict[str, Any]]
) -> None:
    housing = _group(tree, "Vivienda")
    rent = _child(housing, "Arriendo")
    cases = [
        (rent["id"], {"parent_id": _group(tree, "Ingresos")["id"]}, 422, "same kind"),
        (housing["id"], {"parent_id": _group(tree, "Salud")["id"]}, 422, "cannot be nested"),
        (housing["id"], {"parent_id": housing["id"]}, 422, "its own group"),
        (rent["id"], {"name": "administración"}, 409, "already exists"),
        (rent["id"], {"name": None}, 422, "Request validation failed"),
    ]

    for category_id, fields, status_code, message in cases:
        response = client.patch(f"/v1/categories/{category_id}", json=fields, headers=user_headers)
        assert response.status_code == status_code, fields
        assert message in response.json()["error"]["message"]


# --- Archive ------------------------------------------------------------------------------


def test_archiving_a_group_archives_and_hides_its_categories(
    client: TestClient, user_headers: dict[str, str], tree: list[dict[str, Any]]
) -> None:
    education = _group(tree, "Educación")
    courses = _child(education, "Cursos")

    archived = client.post(f"/v1/categories/{education['id']}/archive", headers=user_headers)
    blocked = client.post(f"/v1/categories/{courses['id']}/unarchive", headers=user_headers)

    assert archived.status_code == 200
    assert archived.json()["is_archived"] is True
    assert "Educación" not in [group["name"] for group in _tree(client, user_headers)]
    full = _group(_tree(client, user_headers, include_archived=True), "Educación")
    assert {child["is_archived"] for child in full["children"]} == {True}
    assert blocked.status_code == 409

    restored = client.post(f"/v1/categories/{education['id']}/unarchive", headers=user_headers)

    assert restored.json()["is_archived"] is False
    visible = _group(_tree(client, user_headers), "Educación")
    assert [child["name"] for child in visible["children"]] == ["Colegio y jardín", "Cursos"]


def test_archived_categories_are_hidden_inside_active_groups(
    client: TestClient, user_headers: dict[str, str], tree: list[dict[str, Any]]
) -> None:
    care = _child(_group(tree, "Familia e hijos"), "Cuidado")

    response = client.post(f"/v1/categories/{care['id']}/archive", headers=user_headers)

    assert response.json()["is_archived"] is True
    family = _group(_tree(client, user_headers), "Familia e hijos")
    assert [child["name"] for child in family["children"]] == ["Ropa y artículos"]


def test_archived_groups_accept_no_new_categories(
    client: TestClient, user_headers: dict[str, str], tree: list[dict[str, Any]]
) -> None:
    family_id = _group(tree, "Familia e hijos")["id"]
    client.post(f"/v1/categories/{family_id}/archive", headers=user_headers)

    response = client.post(
        "/v1/categories", json={"name": "Niñera", "parent_id": family_id}, headers=user_headers
    )

    assert response.status_code == 422
    assert "archived group" in response.json()["error"]["message"]


# --- Delete -------------------------------------------------------------------------------


def test_delete_unused_categories(
    client: TestClient, user_headers: dict[str, str], tree: list[dict[str, Any]]
) -> None:
    delivery = _child(_group(tree, "Alimentación"), "Domicilios")
    taxes = _group(tree, "Impuestos")
    food = _group(tree, "Alimentación")

    assert (
        client.delete(f"/v1/categories/{delivery['id']}", headers=user_headers).status_code == 204
    )
    assert client.delete(f"/v1/categories/{taxes['id']}", headers=user_headers).status_code == 204
    with_children = client.delete(f"/v1/categories/{food['id']}", headers=user_headers)

    assert with_children.status_code == 409
    remaining = _tree(client, user_headers)
    assert "Impuestos" not in [group["name"] for group in remaining]
    assert "Domicilios" not in [
        child["name"] for child in _group(remaining, "Alimentación")["children"]
    ]


def test_categories_in_use_cannot_be_deleted(
    client: TestClient, user_headers: dict[str, str], tree: list[dict[str, Any]]
) -> None:
    taxes = _group(tree, "Impuestos")
    account = create_account(client, user_headers)
    create_transaction(
        client,
        user_headers,
        kind="expense",
        account_id=account["id"],
        category_id=taxes["id"],
        amount="50000",
    )

    response = client.delete(f"/v1/categories/{taxes['id']}", headers=user_headers)

    assert response.status_code == 409
    assert "archive or merge" in response.json()["error"]["message"]


# --- Merge --------------------------------------------------------------------------------


def test_merge_category_moves_movements_and_archives_the_source(
    client: TestClient, user_headers: dict[str, str], tree: list[dict[str, Any]]
) -> None:
    restaurants = _child(_group(tree, "Alimentación"), "Restaurantes")
    outings = _child(_group(tree, "Entretenimiento"), "Salidas")
    account = create_account(client, user_headers)
    dinner = create_transaction(
        client,
        user_headers,
        kind="expense",
        account_id=account["id"],
        category_id=restaurants["id"],
        amount="80000",
    )

    response = client.post(
        f"/v1/categories/{restaurants['id']}/merge",
        json={"target_id": outings["id"]},
        headers=user_headers,
    )

    assert response.status_code == 200
    assert response.json()["id"] == outings["id"]
    moved = client.get(f"/v1/transactions/{dinner['id']}", headers=user_headers).json()
    assert moved["category_id"] == outings["id"]
    food = _group(_tree(client, user_headers, include_archived=True), "Alimentación")
    assert _child(food, "Restaurantes")["is_archived"] is True
    # The source is no longer used, so it can now be deleted.
    deleted = client.delete(f"/v1/categories/{restaurants['id']}", headers=user_headers)
    assert deleted.status_code == 204


def test_merge_group_moves_its_categories_to_the_target_group(
    client: TestClient, user_headers: dict[str, str], tree: list[dict[str, Any]]
) -> None:
    family = _group(tree, "Familia e hijos")
    personal = _group(tree, "Personal")

    response = client.post(
        f"/v1/categories/{family['id']}/merge",
        json={"target_id": personal["id"]},
        headers=user_headers,
    )

    assert response.status_code == 200
    after = _tree(client, user_headers)
    assert "Familia e hijos" not in [group["name"] for group in after]
    assert {child["name"] for child in _group(after, "Personal")["children"]} == {
        "Cuidado",
        "Ropa y artículos",
        "Ropa",
        "Cuidado personal",
        "Gimnasio",
    }


def test_merge_validations(
    client: TestClient,
    user_headers: dict[str, str],
    other_headers: dict[str, str],
    tree: list[dict[str, Any]],
) -> None:
    housing = _group(tree, "Vivienda")
    credits = _group(tree, "Créditos")
    rent = _child(housing, "Arriendo")
    salary = _child(_group(tree, "Ingresos"), "Salario")
    archived = _child(_group(tree, "Salud"), "Consultas")
    client.post(f"/v1/categories/{archived['id']}/archive", headers=user_headers)
    other_id = _group(_tree(client, other_headers), "Vivienda")["id"]
    cases = [
        (rent["id"], salary["id"], 422, "same kind"),
        (rent["id"], rent["id"], 422, "into itself"),
        (rent["id"], archived["id"], 422, "archived category"),
        (housing["id"], rent["id"], 422, "its own categories"),
        (
            housing["id"],
            _child(credits, "Vehículo")["id"],
            422,
            "only be merged into another group",
        ),
        (rent["id"], other_id, 404, "Target category not found"),
    ]

    for source_id, target_id, status_code, message in cases:
        response = client.post(
            f"/v1/categories/{source_id}/merge", json={"target_id": target_id}, headers=user_headers
        )
        assert response.status_code == status_code, (source_id, target_id)
        assert message in response.json()["error"]["message"]


def test_merge_rejects_name_clashes_in_the_target_group(
    client: TestClient, user_headers: dict[str, str], tree: list[dict[str, Any]]
) -> None:
    housing = _group(tree, "Vivienda")
    other = _create(client, user_headers, name="Hogar", kind="expense")
    _create(client, user_headers, name="arriendo", parent_id=other["id"])

    response = client.post(
        f"/v1/categories/{housing['id']}/merge",
        json={"target_id": other["id"]},
        headers=user_headers,
    )

    assert response.status_code == 409
    assert "Arriendo" in response.json()["error"]["message"]
    assert _group(_tree(client, user_headers), "Vivienda")["is_archived"] is False


# --- Isolation ----------------------------------------------------------------------------


def test_other_users_categories_are_not_found(
    client: TestClient, user_headers: dict[str, str], other_headers: dict[str, str]
) -> None:
    category = _group(_tree(client, user_headers), "Impuestos")
    target = _group(_tree(client, other_headers), "Otros gastos")
    url = f"/v1/categories/{category['id']}"

    responses = [
        client.patch(url, json={"name": "Mine"}, headers=other_headers),
        client.post(f"{url}/archive", headers=other_headers),
        client.post(f"{url}/unarchive", headers=other_headers),
        client.post(f"{url}/merge", json={"target_id": target["id"]}, headers=other_headers),
        client.delete(url, headers=other_headers),
    ]

    for response in responses:
        assert response.status_code == 404
        assert response.json() == {"error": {"code": "not_found", "message": "Category not found"}}
    assert _group(_tree(client, user_headers), "Impuestos")["name"] == "Impuestos"


def test_categories_require_authentication(client: TestClient) -> None:
    assert client.get("/v1/categories").status_code == 401
