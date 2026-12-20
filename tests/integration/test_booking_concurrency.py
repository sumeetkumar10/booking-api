"""Double-booking under real concurrency.

Unlike the rest of the suite, these tests use independent sessions (one connection each)
that really commit, so they clean up the tables afterwards.
"""

import asyncio
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.exceptions import ConflictError
from app.models.booking import Booking
from app.repositories.booking import BookingRepository
from app.schemas.booking import BookingCreate
from app.services.booking import BookingService
from tests.factories import make_resource, make_user, slot

pytestmark = pytest.mark.concurrency

ATTEMPTS = 8


@pytest.fixture
async def committed_sessions(
    engine: AsyncEngine,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    yield async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.execute(
            text("TRUNCATE bookings, resources, refresh_tokens, users RESTART IDENTITY CASCADE")
        )


@pytest.mark.parametrize("precheck", [True, False], ids=["with-precheck", "constraint-only"])
async def test_only_one_of_many_concurrent_bookings_wins(
    committed_sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    precheck: bool,
) -> None:
    async with committed_sessions() as session:
        user = await make_user(session, email="racer@example.com")
        resource = await make_resource(session, name="Hot Desk")
        await session.commit()

    if not precheck:
        # Simulate every request passing the application-level check at the same instant:
        # only the database EXCLUDE constraint is left to prevent the double booking.
        async def _no_overlap(*_: object) -> None:
            return None

        monkeypatch.setattr(BookingRepository, "find_overlapping", _no_overlap)

    start, end = slot(hour=9)
    data = BookingCreate(resource_id=resource.id, start_at=start, end_at=end)

    async def attempt() -> Booking:
        async with committed_sessions() as session:
            return await BookingService(session, settings).create(user, data)

    results = await asyncio.gather(*(attempt() for _ in range(ATTEMPTS)), return_exceptions=True)

    winners = [r for r in results if isinstance(r, Booking)]
    conflicts = [r for r in results if isinstance(r, ConflictError)]
    unexpected = [r for r in results if not isinstance(r, Booking | ConflictError)]
    assert not unexpected, unexpected
    assert len(winners) == 1
    assert len(conflicts) == ATTEMPTS - 1
    assert {c.code for c in conflicts} == {"booking_conflict"}

    async with committed_sessions() as session:
        count = await session.scalar(text("SELECT count(*) FROM bookings"))
    assert count == 1
