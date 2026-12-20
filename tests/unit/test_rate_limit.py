import logging

import pytest

from app.core.rate_limit import Decision, InMemoryRateLimitStore, RateLimit, client_key


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def store(clock: FakeClock) -> InMemoryRateLimitStore:
    return InMemoryRateLimitStore(clock=clock)


RULE = RateLimit(limit=3, window_seconds=60)
S = "scope"


async def test_allows_a_burst_up_to_limit_then_refuses(store: InMemoryRateLimitStore) -> None:
    for _ in range(3):
        assert (await store.hit(S, "k", RULE)).allowed
    # 3 per 60 s refills one hit every 20 s.
    assert await store.hit(S, "k", RULE) == Decision(allowed=False, retry_after=20)


async def test_tokens_refill_one_interval_at_a_time(
    store: InMemoryRateLimitStore, clock: FakeClock
) -> None:
    for _ in range(3):
        await store.hit(S, "k", RULE)

    clock.now += 15.5
    assert await store.hit(S, "k", RULE) == Decision(allowed=False, retry_after=5)

    clock.now += 4.5  # one refill interval after the burst: exactly one more hit
    assert (await store.hit(S, "k", RULE)).allowed
    assert await store.hit(S, "k", RULE) == Decision(allowed=False, retry_after=20)


async def test_bucket_is_full_again_after_a_quiet_window(
    store: InMemoryRateLimitStore, clock: FakeClock
) -> None:
    for _ in range(3):
        await store.hit(S, "k", RULE)
    clock.now += 60
    for _ in range(3):
        assert (await store.hit(S, "k", RULE)).allowed
    assert not (await store.hit(S, "k", RULE)).allowed


async def test_no_double_burst_around_a_window_edge(
    store: InMemoryRateLimitStore, clock: FakeClock
) -> None:
    # Against a fixed window opened by the first hit, hits just before and just after its
    # edge got 2 + 3 = 5 through within 2 seconds. A bucket never lets more than the limit
    # through at once.
    await store.hit(S, "k", RULE)
    clock.now += 59
    allowed = [(await store.hit(S, "k", RULE)).allowed for _ in range(3)]
    clock.now += 2
    allowed += [(await store.hit(S, "k", RULE)).allowed for _ in range(3)]
    assert allowed.count(True) == 3


async def test_steady_rate_is_limit_per_window(
    store: InMemoryRateLimitStore, clock: FakeClock
) -> None:
    allowed = 0
    for _ in range(600):  # one attempt per second for 10 minutes
        allowed += (await store.hit(S, "k", RULE)).allowed
        clock.now += 1
    # The initial burst of 3, then one every 20 s.
    assert allowed == 3 + 600 // 20 - 1


async def test_refused_hits_do_not_delay_recovery(
    store: InMemoryRateLimitStore, clock: FakeClock
) -> None:
    for _ in range(3):
        await store.hit(S, "k", RULE)
    for _ in range(3):
        clock.now += 5
        assert not (await store.hit(S, "k", RULE)).allowed
    clock.now += 5  # 20 s after the burst, despite the refused hits in between
    assert (await store.hit(S, "k", RULE)).allowed


async def test_limit_is_exact_when_the_interval_is_not_a_round_number(
    store: InMemoryRateLimitStore,
) -> None:
    rule = RateLimit(limit=7, window_seconds=60)  # 60 / 7 is not exact in floating point
    assert all([(await store.hit(S, "k", rule)).allowed for _ in range(7)])
    assert not (await store.hit(S, "k", rule)).allowed


async def test_updated_keys_move_behind_older_ones_for_expiry(
    store: InMemoryRateLimitStore, clock: FakeClock
) -> None:
    await store.hit(S, "a", RULE)  # t=0, expires at 60
    clock.now += 10
    await store.hit(S, "b", RULE)  # t=10, expires at 70
    clock.now += 10
    await store.hit(S, "a", RULE)  # t=20: a now expires at 80, after b
    clock.now += 55  # t=75: past b's expiry, not a's
    await store.hit(S, "c", RULE)
    # b was moved to the front, so it is dropped even though it was added after a.
    assert store.size(S) == 2


async def test_keys_are_independent(store: InMemoryRateLimitStore) -> None:
    for _ in range(3):
        await store.hit(S, "a", RULE)
    assert not (await store.hit(S, "a", RULE)).allowed
    assert (await store.hit(S, "b", RULE)).allowed


async def test_same_key_in_different_scopes_is_independent(
    store: InMemoryRateLimitStore,
) -> None:
    for _ in range(3):
        await store.hit("one", "k", RULE)
    assert not (await store.hit("one", "k", RULE)).allowed
    assert (await store.hit("two", "k", RULE)).allowed


async def test_reset_clears_a_key(store: InMemoryRateLimitStore) -> None:
    for _ in range(3):
        await store.hit(S, "k", RULE)
    await store.reset(S, "k")
    assert (await store.hit(S, "k", RULE)).allowed
    await store.reset(S, "never-seen")  # no error
    await store.reset("never-seen", "k")


async def test_expired_windows_are_dropped(store: InMemoryRateLimitStore, clock: FakeClock) -> None:
    await store.hit(S, "old-1", RULE)
    await store.hit(S, "old-2", RULE)
    clock.now += 61
    await store.hit(S, "new", RULE)
    assert store.size(S) == 1


# --- a full scope fails closed and never evicts live windows -----------------


async def test_full_scope_refuses_new_keys_until_a_window_expires(clock: FakeClock) -> None:
    store = InMemoryRateLimitStore(clock=clock, max_keys_per_scope=2)
    await store.hit(S, "a", RULE)
    clock.now += 10
    await store.hit(S, "b", RULE)

    assert await store.hit(S, "c", RULE) == Decision(allowed=False, retry_after=50)
    assert store.size(S) == 2

    clock.now += 50  # "a" expires
    assert (await store.hit(S, "c", RULE)).allowed


async def test_flood_of_new_keys_does_not_reset_a_live_counter(clock: FakeClock) -> None:
    store = InMemoryRateLimitStore(clock=clock, max_keys_per_scope=2)
    for _ in range(2):
        await store.hit(S, "victim", RULE)

    for i in range(1000):
        await store.hit(S, f"flood-{i}", RULE)

    assert (await store.hit(S, "victim", RULE)).allowed  # third and last allowed attempt
    assert not (await store.hit(S, "victim", RULE)).allowed


async def test_full_scope_does_not_affect_other_scopes(clock: FakeClock) -> None:
    store = InMemoryRateLimitStore(clock=clock, max_keys_per_scope=1)
    await store.hit("ip", "1.1.1.1", RULE)
    assert not (await store.hit("ip", "2.2.2.2", RULE)).allowed
    assert (await store.hit("account", "victim", RULE)).allowed


async def test_full_scope_logs_one_warning_until_it_recovers(
    clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    store = InMemoryRateLimitStore(clock=clock, max_keys_per_scope=1)
    await store.hit(S, "a", RULE)
    with caplog.at_level(logging.WARNING, logger="app.core.rate_limit"):
        for i in range(5):
            await store.hit(S, f"new-{i}", RULE)
        clock.now += 60
        await store.hit(S, "b", RULE)  # recovers
        await store.hit(S, "c", RULE)  # full again

    assert [r.getMessage().split(" is full")[0] for r in caplog.records] == [
        "Rate-limit scope 'scope'",
        "Rate-limit scope 'scope'",
    ]


async def test_mixed_window_lengths_still_expire_correctly(
    store: InMemoryRateLimitStore, clock: FakeClock
) -> None:
    await store.hit(S, "long", RateLimit(limit=1, window_seconds=600))
    await store.hit(S, "short", RateLimit(limit=1, window_seconds=60))
    clock.now += 61
    # "short" expired but sits behind "long", which is still live.
    assert (await store.hit(S, "short", RateLimit(limit=1, window_seconds=60))).allowed


def test_max_keys_must_be_positive() -> None:
    with pytest.raises(ValueError, match="max_keys_per_scope"):
        InMemoryRateLimitStore(max_keys_per_scope=0)


# --- client keys --------------------------------------------------------------


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("203.0.113.7", "203.0.113.7"),
        ("2001:db8:1:2:aaaa:bbbb:cccc:dddd", "2001:db8:1:2::/64"),
        ("2001:db8:1:2::1", "2001:db8:1:2::/64"),
        ("2001:db8:1:3::1", "2001:db8:1:3::/64"),
        ("::ffff:203.0.113.7", "203.0.113.7"),
        ("fe80::1%eth0", "fe80::/64"),
        ("testclient", "testclient"),
        (None, None),
    ],
)
def test_client_key(host: str | None, expected: str | None) -> None:
    assert client_key(host, ipv6_prefix=64) == expected


def test_client_key_uses_the_configured_ipv6_prefix() -> None:
    assert client_key("2001:db8:1:2::1", ipv6_prefix=56) == "2001:db8:1::/56"
    assert client_key("2001:db8:1:2::1", ipv6_prefix=128) == "2001:db8:1:2::1/128"


def test_long_non_ip_hosts_are_hashed_to_a_fixed_size() -> None:
    key = client_key("x" * 10_000, ipv6_prefix=64)
    assert key is not None
    assert len(key) == 64
