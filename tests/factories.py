import itertools
from datetime import UTC, datetime, timedelta
from functools import lru_cache

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.security import create_access_token, hash_password
from app.models.booking import Booking, BookingStatus
from app.models.resource import Resource
from app.models.user import User, UserRole

DEFAULT_PASSWORD = "correct-horse-battery"
_seq = itertools.count(1)


@lru_cache
def _hash(password: str) -> str:
    return hash_password(password)


async def make_user(
    session: AsyncSession,
    *,
    email: str | None = None,
    password: str = DEFAULT_PASSWORD,
    full_name: str = "Test User",
    role: UserRole = UserRole.USER,
    is_active: bool = True,
) -> User:
    user = User(
        email=(email or f"user{next(_seq)}@example.com").lower(),
        hashed_password=_hash(password),
        full_name=full_name,
        role=role,
        is_active=is_active,
    )
    session.add(user)
    await session.flush()
    return user


def auth_headers(user: User, settings: Settings) -> dict[str, str]:
    token = create_access_token(user_id=user.id, role=user.role.value, settings=settings)
    return {"Authorization": f"Bearer {token}"}


async def make_resource(
    session: AsyncSession, *, name: str | None = None, is_active: bool = True
) -> Resource:
    resource = Resource(name=name or f"Room {next(_seq)}", description=None, is_active=is_active)
    session.add(resource)
    await session.flush()
    return resource


def slot(day: int = 1, hour: int = 10, minutes: int = 60) -> tuple[datetime, datetime]:
    """A UTC time slot `day` days from today at `hour`:00 (day >= 1 is always in the future)."""
    midnight = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    start = midnight + timedelta(days=day, hours=hour)
    return start, start + timedelta(minutes=minutes)


async def make_booking(
    session: AsyncSession,
    *,
    user: User,
    resource: Resource,
    start_at: datetime,
    end_at: datetime,
    status: BookingStatus = BookingStatus.CONFIRMED,
) -> Booking:
    booking = Booking(
        user_id=user.id,
        resource_id=resource.id,
        start_at=start_at,
        end_at=end_at,
        status=status,
        cancelled_at=datetime.now(UTC) if status == BookingStatus.CANCELLED else None,
    )
    session.add(booking)
    await session.flush()
    return booking
