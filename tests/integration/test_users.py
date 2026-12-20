import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app import cli
from app.core.config import Settings
from app.models.user import User, UserRole
from app.repositories.user import UserRepository
from tests.factories import DEFAULT_PASSWORD, make_user


async def test_read_me(user_client: AsyncClient, user: User) -> None:
    response = await user_client.get("/api/v1/users/me")
    assert response.status_code == 200
    assert response.json()["id"] == str(user.id)


async def test_update_my_name(user_client: AsyncClient) -> None:
    response = await user_client.patch("/api/v1/users/me", json={"full_name": "Alice Smith"})
    assert response.status_code == 200
    assert response.json()["full_name"] == "Alice Smith"


async def test_password_change_requires_current_password(user_client: AsyncClient) -> None:
    response = await user_client.patch("/api/v1/users/me", json={"password": "brand-new-pass"})
    assert response.status_code == 422


async def test_password_change_rejects_wrong_current_password(user_client: AsyncClient) -> None:
    response = await user_client.patch(
        "/api/v1/users/me",
        json={"password": "brand-new-pass", "current_password": "not-my-password"},
    )
    assert response.status_code == 401
    assert response.json()["code"] == "invalid_credentials"


async def test_password_change_revokes_sessions_and_new_password_works(
    client: AsyncClient, user_client: AsyncClient, user: User
) -> None:
    old = (
        await client.post(
            "/api/v1/auth/login", data={"username": user.email, "password": DEFAULT_PASSWORD}
        )
    ).json()

    response = await user_client.patch(
        "/api/v1/users/me",
        json={"password": "brand-new-pass", "current_password": DEFAULT_PASSWORD},
    )
    assert response.status_code == 200

    stale = await client.post("/api/v1/auth/refresh", json={"refresh_token": old["refresh_token"]})
    assert stale.status_code == 401
    relogin = await client.post(
        "/api/v1/auth/login", data={"username": user.email, "password": "brand-new-pass"}
    )
    assert relogin.status_code == 200


# --- admin --------------------------------------------------------------------


async def test_regular_user_cannot_list_users(user_client: AsyncClient) -> None:
    response = await user_client.get("/api/v1/users")
    assert response.status_code == 403
    assert response.json()["code"] == "admin_required"


async def test_admin_lists_users_with_pagination_and_filters(
    admin_client: AsyncClient, user: User, db_session: AsyncSession
) -> None:
    for _ in range(3):
        await make_user(db_session)

    page = (await admin_client.get("/api/v1/users", params={"limit": 2})).json()
    assert page["total"] == 5  # admin + alice + 3
    assert len(page["items"]) == 2
    assert page["limit"] == 2
    assert page["offset"] == 0

    admins = (await admin_client.get("/api/v1/users", params={"role": "admin"})).json()
    assert [u["email"] for u in admins["items"]] == ["admin@example.com"]

    bad = await admin_client.get("/api/v1/users", params={"limit": 1000})
    assert bad.status_code == 422


async def test_admin_gets_user_and_404(admin_client: AsyncClient, user: User) -> None:
    assert (await admin_client.get(f"/api/v1/users/{user.id}")).status_code == 200
    missing = await admin_client.get(f"/api/v1/users/{uuid.uuid4()}")
    assert missing.status_code == 404
    assert missing.json()["code"] == "user_not_found"


async def test_admin_promotes_user(admin_client: AsyncClient, user: User) -> None:
    response = await admin_client.patch(f"/api/v1/users/{user.id}", json={"role": "admin"})
    assert response.status_code == 200
    assert response.json()["role"] == "admin"


async def test_admin_deactivation_locks_user_out(
    admin_client: AsyncClient, user_client: AsyncClient, user: User
) -> None:
    response = await admin_client.patch(f"/api/v1/users/{user.id}", json={"is_active": False})
    assert response.status_code == 200
    assert (await user_client.get("/api/v1/users/me")).status_code == 401


async def test_admin_cannot_demote_or_deactivate_self(
    admin_client: AsyncClient, admin: User
) -> None:
    for body in ({"role": "user"}, {"is_active": False}):
        response = await admin_client.patch(f"/api/v1/users/{admin.id}", json=body)
        assert response.status_code == 422
        assert response.json()["code"] == "self_modification_forbidden"


async def test_role_in_token_is_not_trusted(
    user_client: AsyncClient, user: User, db_session: AsyncSession
) -> None:
    """Demoting an admin takes effect immediately, even with a token minted as admin."""
    user.role = UserRole.ADMIN
    await db_session.flush()
    assert (await user_client.get("/api/v1/users")).status_code == 200
    user.role = UserRole.USER
    await db_session.flush()
    assert (await user_client.get("/api/v1/users")).status_code == 403


# --- CLI ----------------------------------------------------------------------


async def test_cli_create_admin_then_promote(
    settings: Settings, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runs against real commits, so it cleans up after itself."""
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    email = "cli-admin@example.com"
    try:
        assert await cli.create_admin(email, "cli-password", "CLI") == f"Created admin {email}"
        assert "Promoted" in await cli.create_admin(email, "cli-password", "CLI")
        async with AsyncSession(engine) as session:
            created = await UserRepository(session).get_by_email(email)
            assert created is not None
            assert created.role == UserRole.ADMIN
    finally:
        async with engine.begin() as conn:
            await conn.execute(delete(User).where(User.email == email))


def test_cli_rejects_short_password(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["create-admin", "--email", "x@example.com", "--password", "short"]) == 1
    assert "at least 8" in capsys.readouterr().err
