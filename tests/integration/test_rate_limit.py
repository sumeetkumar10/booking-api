"""Rate limiting of the auth endpoints, with small limits so the tests stay quick."""

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.core.config import Settings
from app.core.rate_limit import InMemoryRateLimitStore
from app.main import create_app
from app.models.user import User
from app.services.auth import LOGIN_ACCOUNT_IP_SCOPE, LOGIN_ACCOUNT_SCOPE, login_account_key
from tests.factories import DEFAULT_PASSWORD

type ClientFactory = Callable[[str], AbstractAsyncContextManager[AsyncClient]]

LIMITS = {
    "rate_limit_login_per_ip": 5,
    "rate_limit_login_per_account_ip": 3,
    "rate_limit_login_per_account": 6,
    "rate_limit_register_per_ip": 2,
    "rate_limit_refresh_per_ip": 2,
}


def build_app(settings: Settings, db_session: AsyncSession) -> FastAPI:
    application = create_app(settings)

    async def _override_get_db() -> AsyncIterator[AsyncSession]:
        yield db_session

    application.dependency_overrides[get_db] = _override_get_db
    return application


@pytest.fixture
def limited_app(settings: Settings, db_session: AsyncSession) -> FastAPI:
    return build_app(settings.model_copy(update=LIMITS), db_session)


@pytest.fixture
def client_from(limited_app: FastAPI) -> ClientFactory:
    """Clients that share one app (and its counters) but connect from different IPs."""

    @asynccontextmanager
    async def factory(ip: str) -> AsyncIterator[AsyncClient]:
        transport = ASGITransport(app=limited_app, client=(ip, 40000))
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac

    return factory


async def login(client: AsyncClient, email: str, password: str) -> Response:
    return await client.post("/api/v1/auth/login", data={"username": email, "password": password})


def assert_rate_limited(response: Response) -> None:
    assert response.status_code == 429, response.text
    assert response.json()["code"] == "rate_limited"
    assert 1 <= int(response.headers["retry-after"]) <= 3600


# --- login: per IP ------------------------------------------------------------


async def test_login_is_limited_per_ip(client_from: ClientFactory) -> None:
    async with client_from("10.0.0.1") as attacker, client_from("10.0.0.2") as other:
        for i in range(5):
            # Different emails, so only the per-IP limit can trip.
            assert (await login(attacker, f"u{i}@example.com", "x")).status_code == 401
        assert_rate_limited(await login(attacker, "u9@example.com", "x"))

        assert (await login(other, "u9@example.com", "x")).status_code == 401


async def test_ipv6_clients_share_a_bucket_per_64(client_from: ClientFactory) -> None:
    # Rotating the address inside one /64 does not give a fresh per-IP counter.
    for i in range(5):
        async with client_from(f"2001:db8:0:1::{i + 1:x}") as c:
            assert (await login(c, f"v6-{i}@example.com", "x")).status_code == 401
    async with client_from("2001:db8:0:1:ffff:ffff:ffff:ffff") as c:
        assert_rate_limited(await login(c, "v6-9@example.com", "x"))

    async with client_from("2001:db8:0:2::1") as other_network:
        assert (await login(other_network, "v6-9@example.com", "x")).status_code == 401


async def test_ipv4_mapped_ipv6_counts_as_the_ipv4_address(client_from: ClientFactory) -> None:
    async with client_from("10.0.0.50") as v4, client_from("::ffff:10.0.0.50") as mapped:
        for i in range(3):
            assert (await login(v4, f"m{i}@example.com", "x")).status_code == 401
        for i in range(2):
            assert (await login(mapped, f"n{i}@example.com", "x")).status_code == 401
        # 5 hits in total from the one address: both forms are now limited.
        assert_rate_limited(await login(v4, "m9@example.com", "x"))
        assert_rate_limited(await login(mapped, "n9@example.com", "x"))


async def test_requests_without_a_client_address_skip_the_per_ip_limit(
    limited_app: FastAPI, caplog: pytest.LogCaptureFixture
) -> None:
    transport = ASGITransport(app=limited_app, client=None)  # type: ignore[arg-type]
    with caplog.at_level(logging.WARNING, logger="app.api.deps"):
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            for i in range(8):  # more than the per-IP limit of 5
                assert (await login(c, f"anon{i}@example.com", "x")).status_code == 401
            # The account-wide cap still applies (there is no IP for the stricter one).
            for _ in range(6):
                assert (await login(c, "anon-victim@example.com", "x")).status_code == 401
            assert_rate_limited(await login(c, "anon-victim@example.com", "x"))

    warnings = [r for r in caplog.records if "without a client address" in r.getMessage()]
    assert len(warnings) == 1


# --- login: per account -------------------------------------------------------


async def test_failed_logins_lock_the_account_for_that_ip(
    client_from: ClientFactory, user: User
) -> None:
    async with client_from("10.0.1.1") as c:
        for _ in range(3):
            assert (await login(c, user.email, "wrong-password")).status_code == 401
        # From this IP, even the correct password is refused for now.
        blocked = await login(c, user.email, DEFAULT_PASSWORD)
    assert_rate_limited(blocked)
    assert int(blocked.headers["retry-after"]) > 60


async def test_guessing_from_one_ip_does_not_lock_the_owner_out(
    client_from: ClientFactory, user: User
) -> None:
    # The attacker keeps the account limited from their own IP...
    async with client_from("10.0.1.66") as attacker:
        for _ in range(3):
            assert (await login(attacker, user.email, "wrong-password")).status_code == 401
        for _ in range(5):
            assert_rate_limited(await login(attacker, user.email, "wrong-password"))

    # ...but the owner, on another network, still gets in.
    async with client_from("10.0.1.7") as owner:
        assert (await login(owner, user.email, DEFAULT_PASSWORD)).status_code == 200


async def test_account_wide_cap_stops_guessing_spread_over_many_ips(
    client_from: ClientFactory, user: User
) -> None:
    for i in range(2):  # 2 IPs x 3 failures reach the account-wide cap of 6
        async with client_from(f"10.0.1.{100 + i}") as c:
            for _ in range(3):
                assert (await login(c, user.email, "wrong-password")).status_code == 401

    async with client_from("10.0.1.199") as fresh_ip:
        blocked = await login(fresh_ip, user.email, DEFAULT_PASSWORD)
    assert_rate_limited(blocked)
    assert blocked.json()["detail"] == "Too many login attempts for this account, try again later"


async def test_refused_attempts_do_not_count_toward_the_account_cap(
    client_from: ClientFactory, user: User
) -> None:
    async with client_from("10.0.1.150") as attacker:
        for _ in range(3):
            await login(attacker, user.email, "wrong-password")
        for _ in range(10):
            assert_rate_limited(await login(attacker, user.email, "wrong-password"))

    # Only the 3 allowed attempts used the cap of 6, so another IP still has 3.
    async with client_from("10.0.1.151") as c:
        for _ in range(3):
            assert (await login(c, user.email, "wrong-password")).status_code == 401


async def test_account_lock_applies_to_case_variants_of_the_email(
    client_from: ClientFactory, user: User
) -> None:
    async with client_from("10.0.2.1") as c:
        for variant in ("ALICE@example.com", "Alice@Example.com", " alice@example.com"):
            assert (await login(c, variant, "wrong-password")).status_code == 401
        assert_rate_limited(await login(c, user.email, DEFAULT_PASSWORD))


async def test_account_lock_does_not_affect_other_accounts(
    client_from: ClientFactory, user: User
) -> None:
    async with client_from("10.0.3.1") as c:
        for _ in range(3):
            await login(c, "victim@example.com", "wrong-password")
        assert_rate_limited(await login(c, "victim@example.com", "wrong-password"))
        assert (await login(c, user.email, DEFAULT_PASSWORD)).status_code == 200


async def test_successful_login_resets_the_failure_count(
    client_from: ClientFactory, user: User
) -> None:
    async with client_from("10.0.4.1") as c:
        for _ in range(2):
            await login(c, user.email, "wrong-password")
        assert (await login(c, user.email, DEFAULT_PASSWORD)).status_code == 200
        # The count for this IP started again. Without the reset, 2 failures + 1 success
        # would leave no attempt under the limit of 3.
        for _ in range(2):
            assert (await login(c, user.email, "wrong-password")).status_code == 401


async def test_account_lock_looks_the_same_for_unknown_emails(
    client_from: ClientFactory, user: User
) -> None:
    async with client_from("10.0.5.1") as a, client_from("10.0.5.2") as b:
        for _ in range(3):
            await login(a, user.email, "wrong-password")
            await login(b, "ghost@example.com", "wrong-password")
        known = await login(a, user.email, "wrong-password")
        unknown = await login(b, "ghost@example.com", "wrong-password")

    assert known.status_code == unknown.status_code == 429
    assert known.json() == unknown.json()


# --- register / refresh -------------------------------------------------------


async def test_register_is_limited_per_ip(client_from: ClientFactory) -> None:
    async with client_from("10.0.6.1") as c:
        for i in range(2):
            response = await c.post(
                "/api/v1/auth/register",
                json={
                    "email": f"new{i}@example.com",
                    "password": "long-enough-pw",
                    "full_name": "N",
                },
            )
            assert response.status_code == 201
        blocked = await c.post(
            "/api/v1/auth/register",
            json={"email": "new9@example.com", "password": "long-enough-pw", "full_name": "N"},
        )
    assert_rate_limited(blocked)


async def test_refresh_is_limited_per_ip(client_from: ClientFactory) -> None:
    async with client_from("10.0.7.1") as c:
        for _ in range(2):
            response = await c.post("/api/v1/auth/refresh", json={"refresh_token": "guess"})
            assert response.status_code == 401
        assert_rate_limited(await c.post("/api/v1/auth/refresh", json={"refresh_token": "guess"}))


async def test_logout_is_not_limited(client_from: ClientFactory) -> None:
    async with client_from("10.0.8.1") as c:
        for _ in range(10):
            response = await c.post("/api/v1/auth/logout", json={"refresh_token": "x"})
            assert response.status_code == 204


# --- switch -------------------------------------------------------------------


async def test_rate_limiting_can_be_disabled(
    settings: Settings, db_session: AsyncSession, user: User
) -> None:
    app = build_app(settings.model_copy(update={**LIMITS, "rate_limit_enabled": False}), db_session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        for _ in range(8):
            assert (await login(c, user.email, "wrong-password")).status_code == 401
        assert (await login(c, user.email, DEFAULT_PASSWORD)).status_code == 200


# --- store bounds: key size and flooding ---------------------------------------


def account_scope_size(app: FastAPI) -> int:
    store: InMemoryRateLimitStore = app.state.rate_limiter
    return store.size(LOGIN_ACCOUNT_SCOPE)


async def test_overlong_username_is_rejected_without_storing_a_key(
    limited_app: FastAPI, client_from: ClientFactory
) -> None:
    async with client_from("10.0.9.1") as c:
        response = await login(c, "a" * 321, "x")
        assert response.status_code == 401
        assert response.json() == {"detail": "Invalid credentials", "code": "invalid_credentials"}
        assert account_scope_size(limited_app) == 0

        # The longest possible email is still counted as usual.
        assert (await login(c, "a" * 320, "x")).status_code == 401
        assert account_scope_size(limited_app) == 1


async def test_account_keys_are_fixed_size_hashes(
    limited_app: FastAPI, client_from: ClientFactory, user: User
) -> None:
    async with client_from("10.0.10.1") as c:
        await login(c, user.email, "wrong-password")
    store: InMemoryRateLimitStore = limited_app.state.rate_limiter
    keys = list(store._scopes[LOGIN_ACCOUNT_SCOPE])
    assert keys == [login_account_key(user.email)]
    assert len(keys[0]) == 64
    assert user.email not in keys[0]


async def test_flood_of_emails_cannot_reset_an_account_counter(
    settings: Settings, db_session: AsyncSession, user: User
) -> None:
    # One IP with a high per-IP limit, so only the per-account scope is being tested.
    limits = {**LIMITS, "rate_limit_login_per_ip": 1000, "rate_limit_max_keys_per_scope": 3}
    app = build_app(settings.model_copy(update=limits), db_session)
    transport = ASGITransport(app=app, client=("10.0.11.1", 40000))
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        for _ in range(2):
            assert (await login(c, user.email, "wrong-password")).status_code == 401

        # Flood the account scope with new emails: once it is full, new keys are refused
        # instead of evicting the victim's window.
        flood = [(await login(c, f"flood{i}@example.com", "x")).status_code for i in range(20)]
        assert flood[:2] == [401, 401]
        assert set(flood[2:]) == {429}
        assert account_scope_size(app) == 3
        store: InMemoryRateLimitStore = app.state.rate_limiter
        assert store.size(LOGIN_ACCOUNT_IP_SCOPE) == 3

        # The victim's counter survived: one guess left, then locked.
        assert (await login(c, user.email, "wrong-password")).status_code == 401
        assert_rate_limited(await login(c, user.email, DEFAULT_PASSWORD))
