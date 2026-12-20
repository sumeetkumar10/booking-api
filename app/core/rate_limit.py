"""Token-bucket rate limiting for the auth endpoints.

Each key has a bucket of ``limit`` tokens that refills evenly over ``window_seconds``, so a
key can burst up to ``limit`` hits and then gets one more every ``window_seconds / limit``.
Unlike fixed windows, which reset all at once, this never allows a burst of more than
``limit``: there is no window edge to pack twice the limit around. The bucket is tracked
with the generic cell rate algorithm (GCRA): one timestamp per key.

The store is an interface so a shared backend (e.g. Redis) can replace the in-memory one
once the API runs as more than one process. The in-memory store keeps its counters per
process: they reset on restart and are not shared between workers or replicas.
"""

import hashlib
import ipaddress
import logging
import math
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

logger = logging.getLogger(__name__)

type MonotonicClock = Callable[[], float]


@dataclass(frozen=True, slots=True)
class RateLimit:
    """Bursts of up to ``limit`` hits per key, refilling at ``limit`` per ``window_seconds``.

    Over time a key gets at most ``limit`` hits per window on average; within any span of
    ``window_seconds`` it can get up to ``2 * limit - 1``, but never more than ``limit``
    at once.
    """

    limit: int
    window_seconds: int


@dataclass(frozen=True, slots=True)
class Decision:
    allowed: bool
    retry_after: int  # seconds until a retry can succeed; 0 when allowed


class RateLimitStore(Protocol):
    """Counters grouped by scope (e.g. ``login:ip``); a key is unique within its scope."""

    async def hit(self, scope: str, key: str, rule: RateLimit) -> Decision:
        """Count one hit for ``key`` if it is under the limit; refuse it otherwise."""
        ...

    async def reset(self, scope: str, key: str) -> None:
        """Forget every hit recorded for ``key``."""
        ...


# Tolerance for float rounding in the refill interval (e.g. 60 s / 7 hits).
_EPSILON = 1e-6


@dataclass(slots=True)
class _Bucket:
    # GCRA "theoretical arrival time": when the bucket would be full again if no more
    # hits came. Each allowed hit pushes it one refill interval further.
    tat: float
    # When the entry can be dropped: the last allowed hit plus one window. That is never
    # before ``tat`` (the bucket is full by then), and it only grows with each update,
    # so moving an updated entry to the end keeps the scope in expiry order.
    expires_at: float


class InMemoryRateLimitStore:
    """Process-local token buckets, bounded per scope.

    The methods never await while reading and updating a counter, so on one event loop
    each check-and-increment is atomic without a lock.

    Each scope holds at most ``max_keys_per_scope`` live buckets. A live bucket is never
    evicted to make room, because that would reset someone's counter, and flooding a scope
    with new keys would then reopen guessing against an account. When a scope is full,
    hits for keys it already tracks are still counted, and new keys are refused until a
    bucket expires (fail closed). Scopes are separate, so filling one (e.g. with many
    client IPs) cannot touch another (e.g. per-account counters).

    Use one window length per scope: every allowed hit sets its entry to expire one window
    later and moves it to the end, so the scope stays in expiry order and expired entries
    are dropped from the front in O(1) each, without scanning the scope.
    """

    def __init__(
        self, *, max_keys_per_scope: int = 100_000, clock: MonotonicClock = time.monotonic
    ) -> None:
        if max_keys_per_scope < 1:
            raise ValueError("max_keys_per_scope must be at least 1")
        self._scopes: dict[str, OrderedDict[str, _Bucket]] = {}
        self._max_keys = max_keys_per_scope
        self._now = clock
        self._full_scopes: set[str] = set()

    def __len__(self) -> int:
        return sum(len(entries) for entries in self._scopes.values())

    def size(self, scope: str) -> int:
        return len(self._scopes.get(scope, ()))

    async def hit(self, scope: str, key: str, rule: RateLimit) -> Decision:
        now = self._now()
        entries = self._scopes.setdefault(scope, OrderedDict())
        self._drop_expired(entries, now)
        interval = rule.window_seconds / rule.limit

        bucket = entries.get(key)
        if bucket is not None and bucket.expires_at <= now:
            del entries[key]  # expired, but behind a longer window: only with mixed windows
            bucket = None

        if bucket is None:
            if len(entries) >= self._max_keys:
                return self._refuse_new_key(scope, entries, now)
            self._full_scopes.discard(scope)
            entries[key] = _Bucket(tat=now + interval, expires_at=now + rule.window_seconds)
            return Decision(allowed=True, retry_after=0)

        tat = max(bucket.tat, now) + interval
        if tat - now > rule.window_seconds + _EPSILON:
            # Out of tokens. A refused hit changes nothing, so it does not delay recovery.
            retry_at = tat - rule.window_seconds
            return Decision(allowed=False, retry_after=_seconds_until(retry_at, now))

        bucket.tat = tat
        bucket.expires_at = now + rule.window_seconds
        entries.move_to_end(key)
        return Decision(allowed=True, retry_after=0)

    async def reset(self, scope: str, key: str) -> None:
        entries = self._scopes.get(scope)
        if entries is not None:
            entries.pop(key, None)

    @staticmethod
    def _drop_expired(entries: OrderedDict[str, _Bucket], now: float) -> None:
        while entries:
            _, oldest = next(iter(entries.items()))
            if oldest.expires_at > now:
                return
            entries.popitem(last=False)

    def _refuse_new_key(
        self, scope: str, entries: OrderedDict[str, _Bucket], now: float
    ) -> Decision:
        if scope not in self._full_scopes:
            self._full_scopes.add(scope)
            logger.warning(
                "Rate-limit scope %r is full (%d live keys); refusing new keys until buckets"
                " expire. This usually means a flood of distinct IPs or accounts.",
                scope,
                len(entries),
            )
        _, oldest = next(iter(entries.items()))
        return Decision(allowed=False, retry_after=_seconds_until(oldest.expires_at, now))


def _seconds_until(deadline: float, now: float) -> int:
    return max(1, math.ceil(deadline - now))


# Longest client key kept as is; longer non-IP hosts are hashed to a fixed size.
_MAX_RAW_CLIENT_KEY = 64


def client_key(host: str | None, *, ipv6_prefix: int) -> str | None:
    """The per-client rate-limit key for a peer address, or None when there is none.

    One IPv6 subscriber usually controls a whole /64 (or more), so IPv6 addresses are
    grouped by ``ipv6_prefix``: rotating the address within it does not give a fresh
    counter. IPv4-mapped IPv6 addresses count as their IPv4 address. A host that is not an
    IP address (e.g. a test client name) is used as is, hashed when it is long.
    """
    if host is None:
        return None
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if len(host) <= _MAX_RAW_CLIENT_KEY:
            return host
        return hashlib.sha256(host.encode()).hexdigest()
    if isinstance(address, ipaddress.IPv4Address):
        return str(address)
    if address.ipv4_mapped is not None:
        return str(address.ipv4_mapped)
    host_bits = 128 - ipv6_prefix
    # Mask the integer value: this also drops a zone id (fe80::1%eth0).
    return str(ipaddress.IPv6Network((int(address) >> host_bits << host_bits, ipv6_prefix)))
