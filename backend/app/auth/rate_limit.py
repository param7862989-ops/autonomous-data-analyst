"""In-process sliding-window rate limiter.

Limits are per process. With several worker processes the effective limit is multiplied by the
worker count; a shared store (e.g. Redis) would be needed for exact global limits. This trade-off
is documented in docs/KNOWN_LIMITATIONS.md.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from collections.abc import Callable

from app.errors import RateLimitedError

_MAX_KEYS = 50_000


class RateLimiter:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.RLock()
        self._hits: dict[tuple[str, str], deque[float]] = {}
        self._windows: dict[str, float] = {}

    def _window(self, bucket: str, key: str, window_seconds: float, now: float) -> deque[float]:
        self._windows[bucket] = window_seconds
        hits = self._hits.setdefault((bucket, key), deque())
        while hits and hits[0] <= now - window_seconds:
            hits.popleft()
        return hits

    def check(self, bucket: str, key: str, *, limit: int, window_seconds: float) -> None:
        """Raise ``RateLimitedError`` if ``limit`` hits already happened within the window."""
        with self._lock:
            now = self._clock()
            hits = self._window(bucket, key, window_seconds, now)
            if len(hits) >= limit:
                retry_after = max(1, math.ceil(hits[0] + window_seconds - now))
                raise RateLimitedError(
                    "Too many attempts. Wait a moment and try again.",
                    details={"retry_after": retry_after},
                )

    def record(self, bucket: str, key: str, *, window_seconds: float) -> None:
        with self._lock:
            now = self._clock()
            self._window(bucket, key, window_seconds, now).append(now)
            if len(self._hits) > _MAX_KEYS:
                self._prune(now)

    def hit(self, bucket: str, key: str, *, limit: int, window_seconds: float) -> None:
        """Check and record one attempt, as a single step."""
        with self._lock:
            self.check(bucket, key, limit=limit, window_seconds=window_seconds)
            self.record(bucket, key, window_seconds=window_seconds)

    def undo(self, bucket: str, key: str) -> None:
        """Take back the latest attempt: it turned out not to count."""
        with self._lock:
            hits = self._hits.get((bucket, key))
            if hits:
                hits.pop()

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()

    def _prune(self, now: float) -> None:
        # Drop keys whose hits have all left their bucket's window.
        stale = [
            (bucket, key)
            for (bucket, key), hits in self._hits.items()
            if not hits or hits[-1] <= now - self._windows[bucket]
        ]
        for key in stale:
            del self._hits[key]
