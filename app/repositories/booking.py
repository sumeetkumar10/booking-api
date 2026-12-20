import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.exceptions import ConflictError
from app.models.booking import OVERLAP_CONSTRAINT, Booking, BookingStatus
from app.repositories.base import BaseRepository

EXCLUSION_VIOLATION = "23P01"


def _is_overlap_violation(exc: IntegrityError) -> bool:
    # SQLAlchemy wraps the asyncpg error; look at both layers for sqlstate / constraint name.
    for err in (exc.orig, getattr(exc.orig, "__cause__", None)):
        if err is None:
            continue
        if getattr(err, "sqlstate", None) == EXCLUSION_VIOLATION:
            return True
        if getattr(err, "constraint_name", None) == OVERLAP_CONSTRAINT:
            return True
    return False


class BookingRepository(BaseRepository[Booking]):
    model = Booking

    async def add(self, obj: Booking) -> Booking:
        """Insert in a SAVEPOINT; an exclusion violation becomes a ConflictError."""
        try:
            async with self.session.begin_nested():
                self.session.add(obj)
                await self.session.flush()
        except IntegrityError as exc:
            if _is_overlap_violation(exc):
                raise ConflictError(
                    "The time slot overlaps an existing booking", code="booking_conflict"
                ) from exc
            raise
        return obj

    async def get_for_update(self, booking_id: uuid.UUID) -> Booking | None:
        stmt = select(Booking).where(Booking.id == booking_id).with_for_update()
        return await self.session.scalar(stmt)

    async def find_overlapping(
        self, resource_id: uuid.UUID, start_at: datetime, end_at: datetime
    ) -> Booking | None:
        stmt = (
            select(Booking)
            .where(
                Booking.resource_id == resource_id,
                Booking.status == BookingStatus.CONFIRMED,
                Booking.start_at < end_at,
                Booking.end_at > start_at,
            )
            .order_by(Booking.start_at)
            .limit(1)
        )
        return await self.session.scalar(stmt)

    async def busy_slots(
        self, resource_id: uuid.UUID, start_at: datetime, end_at: datetime
    ) -> Sequence[Booking]:
        stmt = (
            select(Booking)
            .where(
                Booking.resource_id == resource_id,
                Booking.status == BookingStatus.CONFIRMED,
                Booking.start_at < end_at,
                Booking.end_at > start_at,
            )
            .order_by(Booking.start_at)
        )
        return (await self.session.scalars(stmt)).all()

    async def list(
        self,
        *,
        user_id: uuid.UUID | None = None,
        resource_id: uuid.UUID | None = None,
        status: BookingStatus | None = None,
        window_start: datetime | None = None,
        window_end: datetime | None = None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[Booking], int]:
        conditions: list[Any] = []
        if user_id is not None:
            conditions.append(Booking.user_id == user_id)
        if resource_id is not None:
            conditions.append(Booking.resource_id == resource_id)
        if status is not None:
            conditions.append(Booking.status == status)
        # Window filters select bookings that overlap [window_start, window_end).
        if window_start is not None:
            conditions.append(Booking.end_at > window_start)
        if window_end is not None:
            conditions.append(Booking.start_at < window_end)
        stmt = select(Booking).where(*conditions).order_by(Booking.start_at, Booking.id)
        return await self.paginate(stmt, limit=limit, offset=offset)
