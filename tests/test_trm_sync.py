import json
from datetime import date
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI

from app import cli
from app.core.config import Settings
from app.currencies.domain import ExchangeRate, ExchangeRateSourceError, RateSource, TrmQuote
from app.currencies.infrastructure import SqlAlchemyExchangeRateRepository
from app.currencies.service import ExchangeRateService, TrmSyncResult, TrmSyncService
from app.currencies.trm import DatosGovTrmSource
from tests.support import FrozenClock


class FakeTrmSource:
    def __init__(self, quotes: list[TrmQuote] | None = None, error: str | None = None) -> None:
        self.quotes = quotes or []
        self.error = error
        self.requests: list[tuple[date, date]] = []

    def fetch(self, start: date, end: date) -> list[TrmQuote]:
        self.requests.append((start, end))
        if self.error is not None:
            raise ExchangeRateSourceError(self.error)
        return self.quotes


def _quote(valid_from: str, valid_to: str, rate: str) -> TrmQuote:
    return TrmQuote(date.fromisoformat(valid_from), date.fromisoformat(valid_to), Decimal(rate))


# Friday's TRM also covers the weekend; Monday 2026-01-12 is a holiday in Colombia.
QUOTES = [
    _quote("2026-01-08", "2026-01-08", "3900.10"),
    _quote("2026-01-09", "2026-01-12", "3910.20"),
    _quote("2026-01-13", "2026-01-13", "3920.30"),
]


def _rates(app: FastAPI) -> dict[date, ExchangeRate]:
    with app.state.session_factory() as session:
        rates = SqlAlchemyExchangeRateRepository(session).list(currency="USD", start=None, end=None)
    return {rate.rate_date: rate for rate in rates}


def _sync(
    app: FastAPI, clock: FrozenClock, source: FakeTrmSource, start: date, end: date
) -> TrmSyncResult:
    with app.state.session_factory() as session:
        service = TrmSyncService(
            rates=SqlAlchemyExchangeRateRepository(session), source=source, clock=clock
        )
        result = service.sync(start, end)
        session.commit()
    return result


def test_sync_stores_one_rate_per_calendar_day_inside_the_range(
    app: FastAPI, clock: FrozenClock
) -> None:
    source = FakeTrmSource(QUOTES)

    result = _sync(app, clock, source, date(2026, 1, 9), date(2026, 1, 13))

    rates = _rates(app)
    assert source.requests == [(date(2026, 1, 9), date(2026, 1, 13))]
    assert (result.inserted, result.updated, result.unchanged, result.kept_manual) == (5, 0, 0, 0)
    assert sorted(rates) == [date(2026, 1, day) for day in range(9, 14)]
    assert rates[date(2026, 1, 11)].rate == Decimal("3910.20")
    assert rates[date(2026, 1, 13)].rate == Decimal("3920.30")
    assert {rate.source for rate in rates.values()} == {RateSource.TRM}


def test_sync_is_idempotent_and_updates_changed_values(app: FastAPI, clock: FrozenClock) -> None:
    _sync(app, clock, FakeTrmSource(QUOTES), date(2026, 1, 8), date(2026, 1, 13))

    again = _sync(app, clock, FakeTrmSource(QUOTES), date(2026, 1, 8), date(2026, 1, 13))
    corrected = [*QUOTES[:2], _quote("2026-01-13", "2026-01-13", "3921.00")]
    changed = _sync(app, clock, FakeTrmSource(corrected), date(2026, 1, 8), date(2026, 1, 13))

    assert (again.inserted, again.updated, again.unchanged) == (0, 0, 6)
    assert (changed.inserted, changed.updated, changed.unchanged) == (0, 1, 5)
    assert _rates(app)[date(2026, 1, 13)].rate == Decimal("3921.00")


def test_sync_never_overwrites_manual_rates(app: FastAPI, clock: FrozenClock) -> None:
    with app.state.session_factory() as session:
        rates = ExchangeRateService(rates=SqlAlchemyExchangeRateRepository(session), clock=clock)
        rates.set_manual_rate("USD", date(2026, 1, 10), "4000")
        session.commit()

    result = _sync(app, clock, FakeTrmSource(QUOTES), date(2026, 1, 8), date(2026, 1, 13))

    stored = _rates(app)[date(2026, 1, 10)]
    assert result.kept_manual == 1
    assert (stored.rate, stored.source) == (Decimal("4000"), RateSource.MANUAL)


# --- datos.gov.co adapter -----------------------------------------------------------------


class FakeHttp:
    def __init__(self, pages: list[object]) -> None:
        self.pages = pages
        self.urls: list[str] = []

    def __call__(self, url: str) -> bytes:
        self.urls.append(url)
        return json.dumps(self.pages[len(self.urls) - 1]).encode()


def _record(start: str, end: str, value: str) -> dict[str, str]:
    return {
        "valor": value,
        "unidad": "COP",
        "vigenciadesde": f"{start}T00:00:00.000",
        "vigenciahasta": f"{end}T00:00:00.000",
    }


def test_adapter_queries_overlapping_records_and_follows_pages() -> None:
    http = FakeHttp(
        [
            [
                _record("2026-01-08", "2026-01-08", "3900.10"),
                _record("2026-01-09", "2026-01-12", "3910.2"),
            ],
            [_record("2026-01-13", "2026-01-13", "3920.30")],
        ]
    )
    source = DatosGovTrmSource(http_get=http, page_size=2)

    quotes = source.fetch(date(2026, 1, 8), date(2026, 1, 13))

    assert quotes == QUOTES
    assert len(http.urls) == 2
    first = urlsplit(http.urls[0])
    params = parse_qs(first.query)
    assert f"{first.scheme}://{first.netloc}{first.path}" == (
        "https://www.datos.gov.co/resource/32sa-8pi3.json"
    )
    assert params["$where"] == [
        "vigenciahasta >= '2026-01-08T00:00:00' AND vigenciadesde <= '2026-01-13T00:00:00'"
    ]
    assert params["$order"] == ["vigenciadesde ASC"]
    assert (params["$limit"], params["$offset"]) == (["2"], ["0"])
    assert parse_qs(urlsplit(http.urls[1]).query)["$offset"] == ["2"]


@pytest.mark.parametrize(
    "page",
    [
        {"error": "not a list"},
        [{"unidad": "COP", "vigenciadesde": "2026-01-08T00:00:00.000"}],
        [_record("2026-01-08", "2026-01-08", "abc")],
        [_record("2026-01-08", "2026-01-08", "-1")],
        [{**_record("2026-01-08", "2026-01-08", "3900"), "unidad": "USD"}],
        [_record("2026-01-09", "2026-01-08", "3900")],
    ],
)
def test_adapter_rejects_unusable_responses(page: object) -> None:
    source = DatosGovTrmSource(http_get=FakeHttp([page]))

    with pytest.raises(ExchangeRateSourceError):
        source.fetch(date(2026, 1, 8), date(2026, 1, 8))


def test_adapter_wraps_network_errors() -> None:
    def failing_get(_url: str) -> bytes:
        raise TimeoutError("timed out")

    with pytest.raises(ExchangeRateSourceError, match="Could not reach datos.gov.co"):
        DatosGovTrmSource(http_get=failing_get).fetch(date(2026, 1, 8), date(2026, 1, 8))


# --- CLI ----------------------------------------------------------------------------------


def test_cli_sync_trm_imports_rates(
    app: FastAPI, settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    source = FakeTrmSource(QUOTES)

    exit_code = cli.main(
        ["fx", "sync-trm", "--from", "2026-01-08", "--to", "2026-01-13"],
        settings=settings,
        trm_source=source,
    )

    assert exit_code == 0
    assert capsys.readouterr().out.strip() == (
        "TRM 2026-01-08..2026-01-13: 6 inserted, 0 updated, 0 unchanged, 0 manual rates kept"
    )
    assert len(_rates(app)) == 6


def test_cli_sync_trm_reports_source_errors(
    app: FastAPI, settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code = cli.main(
        ["fx", "sync-trm", "--from", "2026-01-08", "--to", "2026-01-13"],
        settings=settings,
        trm_source=FakeTrmSource(error="HTTP Error 503"),
    )

    assert exit_code == 1
    assert "Could not fetch the TRM: HTTP Error 503" in capsys.readouterr().err
    assert _rates(app) == {}


def test_cli_sync_trm_rejects_inverted_ranges(
    app: FastAPI, settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code = cli.main(
        ["fx", "sync-trm", "--from", "2026-01-13", "--to", "2026-01-08"],
        settings=settings,
        trm_source=FakeTrmSource(QUOTES),
    )

    assert exit_code == 1
    assert "'from' must be on or before 'to'" in capsys.readouterr().err
