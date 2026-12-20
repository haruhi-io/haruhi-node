"""Per-key rate limits at the gateway.

The home Caddy already limits per IP. These limits follow a key instead, so
one miner or validator identity can't flood the gateway from many
addresses. They run only after the request is authenticated: nobody can use
up someone else's limit by naming their key.

Sliding window: at most `events` accepted requests in any `window_s`
seconds. A refused request is not counted, so a client that waits for
Retry-After always gets back in.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque


class RateLimited(Exception):
    def __init__(self, retry_after_s: float) -> None:
        super().__init__(f"rate limit reached; retry in {retry_after_s:.0f}s")
        self.retry_after_s = retry_after_s


class KeyedLimiter:
    """`events` <= 0 turns the limiter off."""

    def __init__(self, events: int, window_s: float = 60.0) -> None:
        self.events = int(events)
        self.window_s = float(window_s)
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        self._next_sweep = 0.0

    @property
    def enabled(self) -> bool:
        return self.events > 0 and self.window_s > 0

    def check(self, key: str, now: float | None = None) -> None:
        """Count one request for `key`, or raise RateLimited without counting it."""
        if not self.enabled:
            return
        now = time.monotonic() if now is None else now
        cutoff = now - self.window_s
        with self._lock:
            if now >= self._next_sweep:
                self._sweep_locked(cutoff)
                self._next_sweep = now + self.window_s
            hits = self._hits.setdefault(key, deque())
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= self.events:
                raise RateLimited(max(1.0, hits[0] + self.window_s - now))
            hits.append(now)

    def _sweep_locked(self, cutoff: float) -> None:
        """Forget keys with no request inside the window, so memory stays bounded."""
        for key in [k for k, h in self._hits.items() if not h or h[-1] <= cutoff]:
            del self._hits[key]

    def __len__(self) -> int:
        with self._lock:
            return len(self._hits)


def retry_after_header(exc: RateLimited) -> dict[str, str]:
    return {"Retry-After": str(int(math.ceil(exc.retry_after_s)))}
