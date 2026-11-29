"""Time source abstraction.

Every component that needs the current time receives a ``Clock`` instead of calling
``datetime.now()`` directly, so tests can freeze and advance time deterministically.
"""

from datetime import UTC, date, datetime
from typing import Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Request


class Clock(Protocol):
    def now(self) -> datetime:
        """Return the current time as a timezone-aware UTC datetime."""
        ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


def get_clock(request: Request) -> Clock:
    """FastAPI dependency returning the clock configured on the application."""
    return request.app.state.clock


def local_today(clock: Clock, timezone: str) -> date:
    """Today's date in ``timezone`` (a user's IANA zone, e.g. ``America/Bogota``)."""
    return clock.now().astimezone(ZoneInfo(timezone)).date()


def is_valid_timezone(name: str) -> bool:
    """Return True when ``name`` is a known IANA timezone (e.g. ``America/Bogota``)."""
    if not name:
        return False
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True
