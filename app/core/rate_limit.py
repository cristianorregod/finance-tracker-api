"""In-process rate limiting.

Counts live in this process only: on serverless hosting every instance keeps its own window
and loses it on restart, so the limit is a brake against runaway clients, not a guarantee
(see docs/design/phase-4-capture.md, section 3).
"""

import math
import threading
from collections import deque
from collections.abc import Hashable
from datetime import datetime, timedelta

from app.core.clock import Clock


class SlidingWindowRateLimiter:
    """Allows at most ``limit`` hits per ``window`` for each key."""

    def __init__(self, *, limit: int, window: timedelta, clock: Clock) -> None:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        self._limit = limit
        self._window = window
        self._clock = clock
        self._hits: dict[Hashable, deque[datetime]] = {}
        # Sync endpoints run in a thread pool, so several requests can hit at once.
        self._lock = threading.Lock()

    def hit(self, key: Hashable) -> int | None:
        """Record a hit for ``key``. Returns None when allowed, otherwise the whole seconds
        until the oldest hit leaves the window. Rejected hits are not recorded."""
        now = self._clock.now()
        cutoff = now - self._window
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= self._limit:
                wait = (hits[0] - cutoff).total_seconds()
                return max(1, math.ceil(wait))
            hits.append(now)
            return None
