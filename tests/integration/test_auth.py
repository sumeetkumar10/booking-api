from datetime import UTC, datetime, timedelta

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import hash_refresh_token
from app.models.refresh_token import RefreshToken
from app.models.user import User
from tests.factories import DEFAULT_PASSWORD, make_user


async def login(client: AsyncClient, email: str, password: str = DEFAULT_PASSWORD) -> dict:
    response = await client.post(
        "/api/v1/auth/login", data={"username": email, "password": password}
    )
    assert response.status_code == 200, response.text
    return response.json()


# --- register ---------------------------------------------------------------


async def test_register_creates_regular_user(client: AsyncClient) -> None:
    response = await client.post(
        "/api/v1/auth/register",
        json={"email": "New.Person@Example.com", "password": "long-enough-pw", "full_name": "N P"},
    )
    assert response.status_code == 201
    body = response.json()
    assert body["email"] == "new.person@example.com"
    assert body["role"] == "user"
    assert body["is_active"] is True
    assert "hashed_password" not in body


async def test_register_rejects_duplicate_email_case_insensitively(
    client: AsyncClient, user: User
) -> None:
    response = await client.post(
        "/api/v1/auth/register",
        json={"email": "ALICE@example.com", "password": "long-enough-pw", "full_name": "Dup"},
    )
    assert response.status_code == 409
    assert response.json()["code"] == "email_taken"


async def test_register_validates_input(client: AsyncClient) -> None:
    response = await client.post(
        "/api/v1/auth/register",
        json={"email": "not-an-email", "password": "short", "full_name": ""},
    )
    assert response.status_code == 422


async def test_register_ignores_role_field(client: AsyncClient) -> None:
    response = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "sneaky@example.com",
            "password": "long-enough-pw",
            "full_name": "Sneaky",
            "role": "admin",
        },
    )
    assert response.status_code == 201
    assert response.json()["role"] == "user"


# --- login ------------------------------------------------------------------


async def test_login_returns_token_pair_usable_for_requests(
    client: AsyncClient, user: User
) -> None:
    tokens = await login(client, "Alice@Example.com")
    assert tokens["token_type"] == "bearer"
    assert tokens["expires_in"] == 15 * 60

    me = await client.get(
        "/api/v1/users/me", headers={"Authorization": f"Bearer {tokens['access_token']}"}
    )
    assert me.status_code == 200
    assert me.json()["email"] == "alice@example.com"


async def test_login_wrong_password_and_unknown_email_look_identical(
    client: AsyncClient, user: User
) -> None:
    wrong_pw = await client.post(
        "/api/v1/auth/login", data={"username": user.email, "password": "nope-nope"}
    )
    unknown = await client.post(
        "/api/v1/auth/login", data={"username": "ghost@example.com", "password": "nope-nope"}
    )
    assert wrong_pw.status_code == unknown.status_code == 401
    assert (
        wrong_pw.json()
        == unknown.json()
        == {
            "detail": "Invalid credentials",
            "code": "invalid_credentials",
        }
    )
    assert wrong_pw.headers["www-authenticate"] == "Bearer"


async def test_login_inactive_user_forbidden(client: AsyncClient, db_session: AsyncSession) -> None:
    await make_user(db_session, email="inactive@example.com", is_active=False)
    response = await client.post(
        "/api/v1/auth/login",
        data={"username": "inactive@example.com", "password": DEFAULT_PASSWORD},
    )
    assert response.status_code == 403
    assert response.json()["code"] == "inactive_user"


# --- refresh / logout ---------------------------------------------------------


async def test_refresh_rotates_tokens(client: AsyncClient, user: User) -> None:
    first = await login(client, user.email)
    response = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": first["refresh_token"]}
    )
    assert response.status_code == 200
    second = response.json()
    assert second["refresh_token"] != first["refresh_token"]
    assert second["access_token"] != first["access_token"]


async def test_refresh_token_reuse_revokes_whole_family(client: AsyncClient, user: User) -> None:
    first = await login(client, user.email)
    rotated = (
        await client.post("/api/v1/auth/refresh", json={"refresh_token": first["refresh_token"]})
    ).json()

    # An attacker replays the old token ...
    replay = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": first["refresh_token"]}
    )
    assert replay.status_code == 401
    assert replay.json()["code"] == "refresh_token_reused"

    # ... which also kills the legitimate, newer token from the same login.
    legit = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": rotated["refresh_token"]}
    )
    assert legit.status_code == 401


async def test_refresh_reuse_does_not_affect_other_sessions(
    client: AsyncClient, user: User
) -> None:
    session_a = await login(client, user.email)
    session_b = await login(client, user.email)
    await client.post("/api/v1/auth/refresh", json={"refresh_token": session_a["refresh_token"]})
    await client.post("/api/v1/auth/refresh", json={"refresh_token": session_a["refresh_token"]})

    other = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": session_b["refresh_token"]}
    )
    assert other.status_code == 200


async def test_refresh_with_unknown_token(client: AsyncClient) -> None:
    response = await client.post("/api/v1/auth/refresh", json={"refresh_token": "garbage"})
    assert response.status_code == 401
    assert response.json()["code"] == "invalid_refresh_token"


async def test_refresh_with_expired_token(
    client: AsyncClient, user: User, db_session: AsyncSession
) -> None:
    tokens = await login(client, user.email)
    stored = await db_session.scalar(
        select(RefreshToken).where(
            RefreshToken.token_hash == hash_refresh_token(tokens["refresh_token"])
        )
    )
    assert stored is not None
    stored.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.flush()

    response = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert response.status_code == 401
    assert response.json()["code"] == "refresh_token_expired"


async def test_refresh_for_deactivated_user(
    client: AsyncClient, user: User, db_session: AsyncSession
) -> None:
    tokens = await login(client, user.email)
    user.is_active = False
    await db_session.flush()
    response = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert response.status_code == 401


async def test_logout_revokes_refresh_token(client: AsyncClient, user: User) -> None:
    tokens = await login(client, user.email)
    response = await client.post(
        "/api/v1/auth/logout", json={"refresh_token": tokens["refresh_token"]}
    )
    assert response.status_code == 204

    again = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert again.status_code == 401


async def test_logout_with_unknown_token_is_silent(client: AsyncClient) -> None:
    response = await client.post("/api/v1/auth/logout", json={"refresh_token": "whatever"})
    assert response.status_code == 204


# --- access token guard -------------------------------------------------------


async def test_protected_route_requires_token(client: AsyncClient) -> None:
    response = await client.get("/api/v1/users/me")
    assert response.status_code == 401
    assert response.json()["code"] == "not_authenticated"
    assert response.headers["www-authenticate"] == "Bearer"


async def test_protected_route_rejects_bad_token(client: AsyncClient) -> None:
    response = await client.get("/api/v1/users/me", headers={"Authorization": "Bearer abc.def"})
    assert response.status_code == 401
    assert response.json()["code"] == "invalid_token"


async def test_access_token_of_deactivated_user_rejected(
    user_client: AsyncClient, user: User, db_session: AsyncSession
) -> None:
    user.is_active = False
    await db_session.flush()
    response = await user_client.get("/api/v1/users/me")
    assert response.status_code == 401
