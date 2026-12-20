"""Fixed-window rate limiting for the auth endpoints.

The store is an interface so a shared backend (e.g. Redis) can replace the in-memory one
once the API runs as more than one process. The in-memory store keeps its counters per
process: they reset on restart and are not shared between workers or replicas.
"""

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

type MonotonicClock = Callable[[], float]


@dataclass(frozen=True, slots=True)
class RateLimit:
    """At most ``limit`` hits per key in each window of ``window_seconds``."""

    limit: int
    window_seconds: int


@dataclass(frozen=True, slots=True)
class Decision:
    allowed: bool
    retry_after: int  # seconds until the key's window resets; 0 when allowed


class RateLimitStore(Protocol):
    async def hit(self, key: str, rule: RateLimit) -> Decision:
        """Count one hit for ``key`` if it is under the limit; refuse it otherwise."""
        ...

    async def reset(self, key: str) -> None:
        """Forget every hit recorded for ``key``."""
        ...


@dataclass(slots=True)
class _Window:
    count: int
    expires_at: float


class InMemoryRateLimitStore:
    """Process-local fixed-window counters.

    The methods never await while reading and updating a counter, so on one event loop
    each check-and-increment is atomic without a lock.

    Memory is bounded: expired windows are swept regularly, and once ``max_keys`` live keys
    exist the oldest window is evicted to make room for a new key.
    """

    def __init__(
        self,
        *,
        max_keys: int = 100_000,
        sweep_interval_seconds: float = 60.0,
        clock: MonotonicClock = time.monotonic,
    ) -> None:
        if max_keys < 1:
            raise ValueError("max_keys must be at least 1")
        self._entries: dict[str, _Window] = {}
        self._max_keys = max_keys
        self._sweep_interval = sweep_interval_seconds
        self._now = clock
        self._next_sweep = clock() + sweep_interval_seconds

    def __len__(self) -> int:
        return len(self._entries)

    async def hit(self, key: str, rule: RateLimit) -> Decision:
        now = self._now()
        self._maybe_sweep(now)

        window = self._entries.get(key)
        if window is None or window.expires_at <= now:
            self._entries.pop(key, None)  # re-insert at the end: dict order is window age
            self._make_room()
            self._entries[key] = _Window(count=1, expires_at=now + rule.window_seconds)
            return Decision(allowed=True, retry_after=0)

        if window.count >= rule.limit:
            return Decision(allowed=False, retry_after=max(1, math.ceil(window.expires_at - now)))

        window.count += 1
        return Decision(allowed=True, retry_after=0)

    async def reset(self, key: str) -> None:
        self._entries.pop(key, None)

    def _maybe_sweep(self, now: float) -> None:
        if now < self._next_sweep:
            return
        self._next_sweep = now + self._sweep_interval
        self._sweep(now)

    def _sweep(self, now: float) -> None:
        expired = [key for key, window in self._entries.items() if window.expires_at <= now]
        for key in expired:
            del self._entries[key]

    def _make_room(self) -> None:
        if len(self._entries) < self._max_keys:
            return
        self._sweep(self._now())
        while len(self._entries) >= self._max_keys:
            del self._entries[next(iter(self._entries))]
