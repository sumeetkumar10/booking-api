import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.factories import make_resource


async def test_admin_creates_resource(admin_client: AsyncClient) -> None:
    response = await admin_client.post(
        "/api/v1/resources", json={"name": "Board Room", "description": "12 seats"}
    )
    assert response.status_code == 201
    body = response.json()
    assert body["name"] == "Board Room"
    assert body["is_active"] is True


async def test_duplicate_name_conflicts(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    await make_resource(db_session, name="Desk 1")
    response = await admin_client.post("/api/v1/resources", json={"name": "Desk 1"})
    assert response.status_code == 409
    assert response.json()["code"] == "name_taken"


@pytest.mark.parametrize(
    ("method", "path"),
    [("post", ""), ("patch", "/{id}"), ("delete", "/{id}")],
)
async def test_regular_users_cannot_manage_resources(
    user_client: AsyncClient, db_session: AsyncSession, method: str, path: str
) -> None:
    resource = await make_resource(db_session)
    url = "/api/v1/resources" + path.format(id=resource.id)
    kwargs = {"json": {"name": "x"}} if method != "delete" else {}
    response = await user_client.request(method.upper(), url, **kwargs)
    assert response.status_code == 403


async def test_users_list_only_active_resources(
    user_client: AsyncClient, admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    await make_resource(db_session, name="A active")
    await make_resource(db_session, name="B inactive", is_active=False)

    as_user = (await user_client.get("/api/v1/resources?include_inactive=true")).json()
    assert [r["name"] for r in as_user["items"]] == ["A active"]

    as_admin = (await admin_client.get("/api/v1/resources?include_inactive=true")).json()
    assert [r["name"] for r in as_admin["items"]] == ["A active", "B inactive"]
    assert as_admin["total"] == 2


async def test_inactive_resource_hidden_from_users(
    user_client: AsyncClient, admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    resource = await make_resource(db_session, is_active=False)
    assert (await user_client.get(f"/api/v1/resources/{resource.id}")).status_code == 404
    assert (await admin_client.get(f"/api/v1/resources/{resource.id}")).status_code == 200


async def test_get_unknown_resource(user_client: AsyncClient) -> None:
    response = await user_client.get(f"/api/v1/resources/{uuid.uuid4()}")
    assert response.status_code == 404
    assert response.json()["code"] == "resource_not_found"


async def test_admin_updates_resource(admin_client: AsyncClient, db_session: AsyncSession) -> None:
    resource = await make_resource(db_session, name="Old")
    response = await admin_client.patch(
        f"/api/v1/resources/{resource.id}",
        json={"name": "New", "description": "Renovated"},
    )
    assert response.status_code == 200
    assert response.json()["name"] == "New"
    assert response.json()["description"] == "Renovated"

    cleared = await admin_client.patch(
        f"/api/v1/resources/{resource.id}", json={"description": None}
    )
    assert cleared.json()["description"] is None
    assert cleared.json()["name"] == "New"


async def test_rename_to_existing_name_conflicts(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    await make_resource(db_session, name="Taken")
    resource = await make_resource(db_session, name="Mine")
    response = await admin_client.patch(f"/api/v1/resources/{resource.id}", json={"name": "Taken"})
    assert response.status_code == 409


async def test_delete_deactivates(admin_client: AsyncClient, db_session: AsyncSession) -> None:
    resource = await make_resource(db_session)
    assert (await admin_client.delete(f"/api/v1/resources/{resource.id}")).status_code == 204
    body = (await admin_client.get(f"/api/v1/resources/{resource.id}")).json()
    assert body["is_active"] is False
    assert (await admin_client.delete(f"/api/v1/resources/{uuid.uuid4()}")).status_code == 404
