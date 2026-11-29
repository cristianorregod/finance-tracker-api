"""Official Colombian TRM (COP per USD) from the datos.gov.co open-data portal.

Dataset "Tasa de Cambio Representativa del Mercado - Historico" (Socrata id ``32sa-8pi3``).
Each record holds ``valor`` (decimal string), ``unidad`` (``"COP"``) and the validity range
``vigenciadesde`` / ``vigenciahasta`` (floating timestamps, both days inclusive).
"""

import json
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from app.currencies.domain import ExchangeRateSourceError, TrmQuote

TRM_DATASET_URL = "https://www.datos.gov.co/resource/32sa-8pi3.json"
TRM_UNIT = "COP"
PAGE_SIZE = 1000
REQUEST_TIMEOUT_SECONDS = 30
# Generic client name: the request carries no personal data.
USER_AGENT = "finance-tracker-api (TRM sync)"

HttpGet = Callable[[str], bytes]


def urllib_get(url: str) -> bytes:
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
        return response.read()


def _parse_day(value: Any, field: str) -> date:
    if not isinstance(value, str):
        raise ExchangeRateSourceError(f"TRM record has no valid {field!r}")
    try:
        return date.fromisoformat(value[:10])
    except ValueError as exc:
        raise ExchangeRateSourceError(f"TRM record has an invalid {field!r}: {value!r}") from exc


def _parse_quote(record: Any) -> TrmQuote:
    if not isinstance(record, dict):
        raise ExchangeRateSourceError("TRM response contains a non-object record")
    unit = record.get("unidad", TRM_UNIT)
    if unit != TRM_UNIT:
        raise ExchangeRateSourceError(f"Unexpected TRM unit {unit!r}")
    try:
        rate = Decimal(str(record["valor"]))
    except (KeyError, InvalidOperation) as exc:
        raise ExchangeRateSourceError("TRM record has no valid 'valor'") from exc
    if not rate.is_finite() or rate <= 0:
        raise ExchangeRateSourceError(f"TRM record has a non-positive 'valor': {rate}")
    valid_from = _parse_day(record.get("vigenciadesde"), "vigenciadesde")
    valid_to = (
        _parse_day(record["vigenciahasta"], "vigenciahasta")
        if record.get("vigenciahasta") is not None
        else valid_from
    )
    if valid_to < valid_from:
        raise ExchangeRateSourceError("TRM record ends before it starts")
    return TrmQuote(valid_from=valid_from, valid_to=valid_to, rate=rate)


class DatosGovTrmSource:
    """``TrmSource`` backed by the Socrata API. The HTTP call is injectable for tests."""

    def __init__(
        self,
        *,
        http_get: HttpGet = urllib_get,
        base_url: str = TRM_DATASET_URL,
        page_size: int = PAGE_SIZE,
    ) -> None:
        self._http_get = http_get
        self._base_url = base_url
        self._page_size = page_size

    def fetch(self, start: date, end: date) -> list[TrmQuote]:
        quotes: list[TrmQuote] = []
        offset = 0
        while True:
            records = self._fetch_page(start, end, offset)
            quotes.extend(_parse_quote(record) for record in records)
            if len(records) < self._page_size:
                return quotes
            offset += self._page_size

    def page_url(self, start: date, end: date, offset: int) -> str:
        # Records whose validity overlaps the requested range.
        where = (
            f"vigenciahasta >= '{start.isoformat()}T00:00:00' "
            f"AND vigenciadesde <= '{end.isoformat()}T00:00:00'"
        )
        query = urllib.parse.urlencode(
            {
                "$where": where,
                "$order": "vigenciadesde ASC",
                "$limit": self._page_size,
                "$offset": offset,
            }
        )
        return f"{self._base_url}?{query}"

    def _fetch_page(self, start: date, end: date, offset: int) -> list[Any]:
        try:
            body = self._http_get(self.page_url(start, end, offset))
        except OSError as exc:  # URLError, HTTPError and timeouts are all OSErrors
            raise ExchangeRateSourceError(f"Could not reach datos.gov.co: {exc}") from exc
        try:
            records = json.loads(body)
        except ValueError as exc:
            raise ExchangeRateSourceError("datos.gov.co returned invalid JSON") from exc
        if not isinstance(records, list):
            raise ExchangeRateSourceError("datos.gov.co returned an unexpected response")
        return records
