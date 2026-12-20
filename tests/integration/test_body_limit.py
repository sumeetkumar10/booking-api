"""Request bodies over MAX_REQUEST_BODY_BYTES are refused with 413 before being parsed."""

from collections.abc import AsyncIterator

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.core.body_limit import BodySizeLimitMiddleware
from app.core.config import Settings
from app.core.rate_limit import InMemoryRateLimitStore
from app.main import create_app
from app.models.user import User
from tests.factories import DEFAULT_PASSWORD

MAX_BYTES = 1024
LOGIN = "/api/v1/auth/login"


@pytest.fixture
def small_app(settings: Settings, db_session: AsyncSession) -> FastAPI:
    application = create_app(
        settings.model_copy(
            update={"max_request_body_bytes": MAX_BYTES, "cors_origins": ["http://web.test"]}
        )
    )

    async def _override_get_db() -> AsyncIterator[AsyncSession]:
        yield db_session

    application.dependency_overrides[get_db] = _override_get_db
    return application


@pytest.fixture
async def small_client(small_app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=small_app), base_url="http://test") as c:
        yield c


def assert_too_large(response: Response) -> None:
    assert response.status_code == 413, response.text
    assert response.json() == {"detail": "Request body too large", "code": "payload_too_large"}


async def chunks(total: int, size: int = 256) -> AsyncIterator[bytes]:
    body = b"username=" + b"a" * total + b"&password=x"
    for start in range(0, len(body), size):
        yield body[start : start + size]


async def test_oversized_login_is_refused_before_anything_is_counted(
    small_app: FastAPI, small_client: AsyncClient
) -> None:
    response = await small_client.post(LOGIN, data={"username": "a" * 2000, "password": "x"})
    assert_too_large(response)
    store: InMemoryRateLimitStore = small_app.state.rate_limiter
    assert len(store) == 0


async def test_oversized_json_body_is_refused(small_client: AsyncClient) -> None:
    response = await small_client.post(
        "/api/v1/auth/register",
        json={"email": "big@example.com", "password": "x" * 2000, "full_name": "Big"},
    )
    assert_too_large(response)


async def test_chunked_body_is_cut_off_once_it_passes_the_limit(
    small_client: AsyncClient,
) -> None:
    response = await small_client.post(
        LOGIN,
        content=chunks(5000),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert "content-length" not in response.request.headers
    assert_too_large(response)


async def test_bodies_within_the_limit_still_work(small_client: AsyncClient, user: User) -> None:
    ok = await small_client.post(LOGIN, data={"username": user.email, "password": DEFAULT_PASSWORD})
    assert ok.status_code == 200

    chunked = await small_client.post(
        LOGIN,
        content=chunks(100),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert chunked.status_code == 401  # parsed normally: unknown user


async def test_browsers_can_read_the_413(small_client: AsyncClient) -> None:
    response = await small_client.post(
        LOGIN,
        data={"username": "a" * 2000, "password": "x"},
        headers={"Origin": "http://web.test"},
    )
    assert_too_large(response)
    assert response.headers["access-control-allow-origin"] == "http://web.test"


def test_max_bytes_must_be_positive() -> None:
    with pytest.raises(ValueError, match="max_bytes"):
        BodySizeLimitMiddleware(FastAPI(), max_bytes=0)
