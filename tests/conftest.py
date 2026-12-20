"""Shared fixtures.

The schema is built once per test session by running the real Alembic migrations against
TEST_DATABASE_URL. Each test then runs inside an outer transaction that is rolled back at
the end; the session joins it with SAVEPOINTs, so service-level commit() calls stay isolated.
"""

import asyncio
import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import NullPool, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from app.api.deps import get_db
from app.core.config import Environment, Settings
from app.main import create_app
from app.models.user import User, UserRole
from tests.factories import auth_headers, make_user

ROOT = Path(__file__).resolve().parent.parent
TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://booking:booking@localhost:5432/booking_test"
)
TEST_JWT_SECRET = "test-only-secret-key-that-is-definitely-long-enough"


def make_alembic_config(database_url: str = TEST_DATABASE_URL) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", database_url)
    cfg.attributes["configure_logger"] = False
    return cfg


async def run_alembic(fn_name: str, *args: str) -> None:
    """Run an Alembic command in a worker thread (env.py calls asyncio.run itself)."""
    fn = getattr(command, fn_name)
    await asyncio.to_thread(fn, make_alembic_config(), *args)


async def reset_schema(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))


@pytest.fixture(scope="session")
def settings() -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        environment=Environment.TEST,
        database_url=TEST_DATABASE_URL,
        jwt_secret_key=TEST_JWT_SECRET,  # type: ignore[arg-type]
    )


@pytest.fixture(scope="session")
async def engine() -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    await reset_schema(eng)
    await run_alembic("upgrade", "head")
    yield eng
    await eng.dispose()


@pytest.fixture
async def db_session(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    async with engine.connect() as conn:
        outer = await conn.begin()
        session = AsyncSession(
            bind=conn,
            join_transaction_mode="create_savepoint",
            expire_on_commit=False,
            autoflush=False,
        )
        try:
            yield session
        finally:
            await session.close()
            await outer.rollback()


@pytest.fixture
def app(settings: Settings, db_session: AsyncSession) -> FastAPI:
    application = create_app(settings)

    async def _override_get_db() -> AsyncIterator[AsyncSession]:
        yield db_session

    application.dependency_overrides[get_db] = _override_get_db
    return application


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


@pytest.fixture
async def user(db_session: AsyncSession) -> User:
    return await make_user(db_session, email="alice@example.com", full_name="Alice")


@pytest.fixture
async def admin(db_session: AsyncSession) -> User:
    return await make_user(
        db_session, email="admin@example.com", full_name="Admin", role=UserRole.ADMIN
    )


@pytest.fixture
async def user_client(app: FastAPI, user: User, settings: Settings) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers=auth_headers(user, settings),
    ) as ac:
        yield ac


@pytest.fixture
async def admin_client(app: FastAPI, admin: User, settings: Settings) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers=auth_headers(admin, settings),
    ) as ac:
        yield ac
