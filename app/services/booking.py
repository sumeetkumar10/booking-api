import uuid
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import Clock, utcnow
from app.core.config import Settings
from app.core.exceptions import BusinessRuleError, ConflictError, NotFoundError
from app.models.booking import Booking, BookingStatus
from app.models.user import User
from app.repositories.booking import BookingRepository
from app.repositories.resource import ResourceRepository
from app.schemas.booking import Availability, BookingCreate, BookingRead, BusySlot
from app.schemas.common import Page

MAX_AVAILABILITY_WINDOW = timedelta(days=31)


def validate_booking_window(
    start_at: datetime, end_at: datetime, *, now: datetime, settings: Settings
) -> None:
    """Pure time rules for a new booking (raises BusinessRuleError)."""
    if end_at <= start_at:
        raise BusinessRuleError("end_at must be after start_at", code="invalid_time_range")
    if start_at <= now:
        raise BusinessRuleError("Bookings must start in the future", code="booking_in_past")
    if start_at > now + timedelta(days=settings.booking_max_days_ahead):
        raise BusinessRuleError(
            f"Bookings can be made at most {settings.booking_max_days_ahead} days ahead",
            code="booking_too_far_ahead",
        )
    duration = end_at - start_at
    if duration < timedelta(minutes=settings.booking_min_minutes):
        raise BusinessRuleError(
            f"Bookings must last at least {settings.booking_min_minutes} minutes",
            code="booking_too_short",
        )
    if duration > timedelta(minutes=settings.booking_max_minutes):
        raise BusinessRuleError(
            f"Bookings may last at most {settings.booking_max_minutes} minutes",
            code="booking_too_long",
        )


class BookingService:
    def __init__(self, session: AsyncSession, settings: Settings, *, clock: Clock = utcnow) -> None:
        self.session = session
        self.settings = settings
        self.bookings = BookingRepository(session)
        self.resources = ResourceRepository(session)
        self._now = clock

    async def create(self, user: User, data: BookingCreate) -> Booking:
        validate_booking_window(data.start_at, data.end_at, now=self._now(), settings=self.settings)

        resource = await self.resources.get(data.resource_id)
        if resource is None:
            raise NotFoundError("Resource not found", code="resource_not_found")
        if not resource.is_active:
            raise ConflictError("Resource is not available for booking", code="resource_inactive")

        # Friendly early check. The EXCLUDE constraint is what actually guarantees no
        # overlap under concurrency; the repository maps its violation to the same error.
        if await self.bookings.find_overlapping(resource.id, data.start_at, data.end_at):
            raise ConflictError(
                "The time slot overlaps an existing booking", code="booking_conflict"
            )

        booking = Booking(
            user_id=user.id,
            resource_id=resource.id,
            start_at=data.start_at,
            end_at=data.end_at,
            notes=data.notes,
        )
        await self.bookings.add(booking)
        await self.session.commit()
        return booking

    async def get(self, booking_id: uuid.UUID, *, viewer: User) -> Booking:
        return self._visible_or_404(await self.bookings.get(booking_id), viewer)

    async def list(
        self,
        *,
        viewer: User,
        user_id: uuid.UUID | None,
        resource_id: uuid.UUID | None,
        status: BookingStatus | None,
        window_start: datetime | None,
        window_end: datetime | None,
        limit: int,
        offset: int,
    ) -> Page[BookingRead]:
        if not viewer.is_admin:
            user_id = viewer.id  # regular users only ever see their own bookings
        items, total = await self.bookings.list(
            user_id=user_id,
            resource_id=resource_id,
            status=status,
            window_start=window_start,
            window_end=window_end,
            limit=limit,
            offset=offset,
        )
        return Page[BookingRead](
            items=[BookingRead.model_validate(b) for b in items],
            total=total,
            limit=limit,
            offset=offset,
        )

    async def cancel(self, booking_id: uuid.UUID, *, viewer: User) -> Booking:
        booking = self._visible_or_404(await self.bookings.get_for_update(booking_id), viewer)
        now = self._now()
        if booking.status == BookingStatus.CANCELLED:
            raise ConflictError("Booking is already cancelled", code="booking_already_cancelled")
        if booking.start_at <= now and not viewer.is_admin:
            raise ConflictError(
                "Bookings that have already started cannot be cancelled",
                code="booking_already_started",
            )
        booking.status = BookingStatus.CANCELLED
        booking.cancelled_at = now
        await self.session.commit()
        return booking

    async def availability(
        self, resource_id: uuid.UUID, start: datetime, end: datetime, *, viewer: User
    ) -> Availability:
        if end <= start:
            raise BusinessRuleError("end must be after start", code="invalid_time_range")
        if end - start > MAX_AVAILABILITY_WINDOW:
            raise BusinessRuleError(
                "The availability window may span at most 31 days", code="window_too_large"
            )
        resource = await self.resources.get(resource_id)
        if resource is None or (not resource.is_active and not viewer.is_admin):
            raise NotFoundError("Resource not found", code="resource_not_found")
        slots = await self.bookings.busy_slots(resource_id, start, end)
        return Availability(
            resource_id=resource_id,
            start=start,
            end=end,
            busy=[BusySlot.model_validate(s) for s in slots],
        )

    @staticmethod
    def _visible_or_404(booking: Booking | None, viewer: User) -> Booking:
        # Non-owners get 404, not 403, so booking ids of other users can't be probed.
        if booking is None or (booking.user_id != viewer.id and not viewer.is_admin):
            raise NotFoundError("Booking not found", code="booking_not_found")
        return booking
