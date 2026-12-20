import pytest

from app.core.rate_limit import Decision, InMemoryRateLimitStore, RateLimit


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


async def test_allows_up_to_limit_then_refuses(store: InMemoryRateLimitStore) -> None:
    for _ in range(3):
        assert (await store.hit("k", RULE)).allowed
    assert await store.hit("k", RULE) == Decision(allowed=False, retry_after=60)


async def test_retry_after_counts_down_and_window_resets(
    store: InMemoryRateLimitStore, clock: FakeClock
) -> None:
    for _ in range(3):
        await store.hit("k", RULE)

    clock.now += 45.5
    assert await store.hit("k", RULE) == Decision(allowed=False, retry_after=15)

    clock.now += 14.5  # exactly at the end of the window
    assert (await store.hit("k", RULE)).allowed


async def test_refused_hits_do_not_extend_the_window(
    store: InMemoryRateLimitStore, clock: FakeClock
) -> None:
    for _ in range(3):
        await store.hit("k", RULE)
    for _ in range(10):
        clock.now += 5
        assert not (await store.hit("k", RULE)).allowed
    clock.now += 10
    assert (await store.hit("k", RULE)).allowed


async def test_keys_are_independent(store: InMemoryRateLimitStore) -> None:
    for _ in range(3):
        await store.hit("a", RULE)
    assert not (await store.hit("a", RULE)).allowed
    assert (await store.hit("b", RULE)).allowed


async def test_reset_clears_a_key(store: InMemoryRateLimitStore) -> None:
    for _ in range(3):
        await store.hit("k", RULE)
    await store.reset("k")
    assert (await store.hit("k", RULE)).allowed
    await store.reset("never-seen")  # no error


async def test_expired_windows_are_swept(clock: FakeClock) -> None:
    store = InMemoryRateLimitStore(clock=clock, sweep_interval_seconds=30)
    await store.hit("old", RULE)
    clock.now += 61
    await store.hit("new", RULE)
    assert len(store) == 1


async def test_key_count_is_capped_by_evicting_oldest(clock: FakeClock) -> None:
    store = InMemoryRateLimitStore(clock=clock, max_keys=2)
    for _ in range(3):
        await store.hit("a", RULE)
    await store.hit("b", RULE)
    await store.hit("c", RULE)

    assert len(store) == 2
    assert (await store.hit("a", RULE)).allowed  # "a" was evicted, so it starts over


def test_max_keys_must_be_positive() -> None:
    with pytest.raises(ValueError, match="max_keys"):
        InMemoryRateLimitStore(max_keys=0)
