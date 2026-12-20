import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status
from pydantic import AwareDatetime

from app.api.deps import BookingServiceDep, CurrentUser, PaginationDep
from app.models.booking import BookingStatus
from app.schemas.booking import BookingCreate, BookingRead
from app.schemas.common import ErrorResponse, Page

router = APIRouter(prefix="/bookings", tags=["bookings"])


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
async def create_booking(
    body: BookingCreate, user: CurrentUser, bookings: BookingServiceDep
) -> BookingRead:
    return BookingRead.model_validate(await bookings.create(user, body))


@router.get("")
async def list_bookings(
    user: CurrentUser,
    bookings: BookingServiceDep,
    page: PaginationDep,
    user_id: Annotated[uuid.UUID | None, Query(description="Admins only")] = None,
    resource_id: uuid.UUID | None = None,
    status_: Annotated[BookingStatus | None, Query(alias="status")] = None,
    window_start: Annotated[
        AwareDatetime | None, Query(alias="from", description="Overlapping from (inclusive)")
    ] = None,
    window_end: Annotated[
        AwareDatetime | None, Query(alias="to", description="Overlapping until (exclusive)")
    ] = None,
) -> Page[BookingRead]:
    """Your own bookings; admins see everyone's and may filter by `user_id`."""
    return await bookings.list(
        viewer=user,
        user_id=user_id,
        resource_id=resource_id,
        status=status_,
        window_start=window_start,
        window_end=window_end,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/{booking_id}", responses={404: {"model": ErrorResponse}})
async def get_booking(
    booking_id: uuid.UUID, user: CurrentUser, bookings: BookingServiceDep
) -> BookingRead:
    return BookingRead.model_validate(await bookings.get(booking_id, viewer=user))


@router.post(
    "/{booking_id}/cancel",
    responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
async def cancel_booking(
    booking_id: uuid.UUID, user: CurrentUser, bookings: BookingServiceDep
) -> BookingRead:
    return BookingRead.model_validate(await bookings.cancel(booking_id, viewer=user))
