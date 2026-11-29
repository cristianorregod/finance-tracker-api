from collections.abc import Iterator
from datetime import date

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.currencies.domain import COP, USD, ExchangeRateMissingError, Money
from app.currencies.infrastructure import SqlAlchemyExchangeRateRepository
from app.currencies.service import ExchangeRateService
from tests.support import FrozenClock


def _put_rate(
    client: TestClient, headers: dict[str, str], day: str, rate: str, currency: str = "USD"
) -> dict[str, object]:
    response = client.put(
        f"/v1/exchange-rates/{currency}/{day}", json={"rate": rate}, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_admin_sets_a_manual_rate(client: TestClient, admin_headers: dict[str, str]) -> None:
    body = _put_rate(client, admin_headers, "2026-01-15", "4100.250", currency="usd")

    assert body == {"currency": "USD", "date": "2026-01-15", "rate": "4100.25", "source": "manual"}


def test_put_replaces_the_rate_of_the_same_day(
    client: TestClient, admin_headers: dict[str, str]
) -> None:
    _put_rate(client, admin_headers, "2026-01-15", "4100")
    _put_rate(client, admin_headers, "2026-01-15", "4200.5")

    response = client.get("/v1/exchange-rates", headers=admin_headers)

    assert response.json() == [
        {"currency": "USD", "date": "2026-01-15", "rate": "4200.5", "source": "manual"}
    ]


def test_regular_users_can_read_but_not_write_rates(
    client: TestClient, admin_headers: dict[str, str], user_headers: dict[str, str]
) -> None:
    _put_rate(client, admin_headers, "2026-01-15", "4100")

    read = client.get("/v1/exchange-rates", headers=user_headers)
    write = client.put(
        "/v1/exchange-rates/USD/2026-01-16", json={"rate": "4000"}, headers=user_headers
    )

    assert read.status_code == 200
    assert len(read.json()) == 1
    assert write.status_code == 403
    assert write.json()["error"]["code"] == "permission_denied"


def test_rates_require_authentication(client: TestClient) -> None:
    assert client.get("/v1/exchange-rates").status_code == 401
    assert client.put("/v1/exchange-rates/USD/2026-01-15", json={"rate": "1"}).status_code == 401


def test_list_filters_by_currency_and_date_range_most_recent_first(
    client: TestClient, admin_headers: dict[str, str]
) -> None:
    for day, rate in [("2026-01-10", "4000"), ("2026-01-12", "4010"), ("2026-01-20", "4020")]:
        _put_rate(client, admin_headers, day, rate)

    response = client.get(
        "/v1/exchange-rates",
        params={"currency": "usd", "from": "2026-01-11", "to": "2026-01-20"},
        headers=admin_headers,
    )

    assert response.status_code == 200
    assert [item["date"] for item in response.json()] == ["2026-01-20", "2026-01-12"]


@pytest.mark.parametrize(
    ("path", "rate", "message"),
    [
        ("/v1/exchange-rates/EUR/2026-01-15", "4100", "Unsupported currency"),
        ("/v1/exchange-rates/COP/2026-01-15", "1", "COP itself has no rate"),
        ("/v1/exchange-rates/USD/2026-01-15", "0", "greater than zero"),
        ("/v1/exchange-rates/USD/2026-01-15", "4,100", "positive decimal string"),
    ],
)
def test_invalid_rates_are_rejected(
    client: TestClient, admin_headers: dict[str, str], path: str, rate: str, message: str
) -> None:
    response = client.put(path, json={"rate": rate}, headers=admin_headers)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert message in response.json()["error"]["message"]


def test_numeric_rates_are_rejected(client: TestClient, admin_headers: dict[str, str]) -> None:
    response = client.put(
        "/v1/exchange-rates/USD/2026-01-15", json={"rate": 4100.25}, headers=admin_headers
    )

    assert response.status_code == 422


def test_invalid_date_range_returns_422(client: TestClient, admin_headers: dict[str, str]) -> None:
    response = client.get(
        "/v1/exchange-rates",
        params={"from": "2026-02-01", "to": "2026-01-01"},
        headers=admin_headers,
    )

    assert response.status_code == 422
    assert "'from' must be on or before 'to'" in response.json()["error"]["message"]


# --- Service: lookup and conversion -------------------------------------------------------


@pytest.fixture
def rate_service(app: FastAPI, clock: FrozenClock) -> Iterator[ExchangeRateService]:
    with app.state.session_factory() as session:
        yield ExchangeRateService(rates=SqlAlchemyExchangeRateRepository(session), clock=clock)
        session.commit()


def test_lookup_uses_the_rate_of_the_day_or_the_most_recent_previous_one(
    rate_service: ExchangeRateService,
) -> None:
    rate_service.set_manual_rate("USD", date(2026, 1, 10), "4000")
    rate_service.set_manual_rate("USD", date(2026, 1, 12), "4010")

    def rate_day(on: date) -> date | None:
        rate = rate_service.find_rate("USD", on)
        return rate.rate_date if rate is not None else None

    assert rate_day(date(2026, 1, 9)) is None
    assert rate_day(date(2026, 1, 10)) == date(2026, 1, 10)
    assert rate_day(date(2026, 1, 11)) == date(2026, 1, 10)
    assert rate_day(date(2026, 3, 1)) == date(2026, 1, 12)


def test_convert_to_cop_with_the_rate_on_or_before_the_date(
    rate_service: ExchangeRateService,
) -> None:
    rate_service.set_manual_rate("USD", date(2026, 1, 10), "4000.50")

    converted = rate_service.convert(Money(2500, USD), COP, date(2026, 1, 11))

    assert converted == Money(10_001_250, COP)
    assert rate_service.convert(Money(700, COP), COP, date(2026, 1, 1)) == Money(700, COP)


def test_convert_without_a_rate_asks_to_register_one(rate_service: ExchangeRateService) -> None:
    with pytest.raises(ExchangeRateMissingError) as error:
        rate_service.convert(Money(100, USD), COP, date(2026, 1, 15))

    assert error.value.code == "exchange_rate_missing"
    assert "PUT /v1/exchange-rates/USD/2026-01-15" in error.value.message
