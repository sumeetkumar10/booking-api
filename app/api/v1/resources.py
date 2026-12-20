import uuid

from fastapi import APIRouter, status
from pydantic import AwareDatetime

from app.api.deps import (
    AdminUser,
    BookingServiceDep,
    CurrentUser,
    PaginationDep,
    ResourceServiceDep,
)
from app.schemas.booking import Availability
from app.schemas.common import Page
from app.schemas.resource import ResourceCreate, ResourceRead, ResourceUpdate

router = APIRouter(prefix="/resources", tags=["resources"])


@router.get("")
async def list_resources(
    user: CurrentUser,
    resources: ResourceServiceDep,
    page: PaginationDep,
    include_inactive: bool = False,
) -> Page[ResourceRead]:
    """Active resources. Admins may pass `include_inactive=true`."""
    return await resources.list(
        viewer=user, include_inactive=include_inactive, limit=page.limit, offset=page.offset
    )


@router.get("/{resource_id}")
async def get_resource(
    resource_id: uuid.UUID, user: CurrentUser, resources: ResourceServiceDep
) -> ResourceRead:
    return ResourceRead.model_validate(await resources.get_visible(resource_id, viewer=user))


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_resource(
    body: ResourceCreate, _: AdminUser, resources: ResourceServiceDep
) -> ResourceRead:
    return ResourceRead.model_validate(await resources.create(body))


@router.patch("/{resource_id}")
async def update_resource(
    resource_id: uuid.UUID, body: ResourceUpdate, _: AdminUser, resources: ResourceServiceDep
) -> ResourceRead:
    return ResourceRead.model_validate(await resources.update(resource_id, body))


@router.delete("/{resource_id}", status_code=status.HTTP_204_NO_CONTENT)
async def deactivate_resource(
    resource_id: uuid.UUID, _: AdminUser, resources: ResourceServiceDep
) -> None:
    await resources.deactivate(resource_id)


@router.get("/{resource_id}/availability")
async def resource_availability(
    resource_id: uuid.UUID,
    start: AwareDatetime,
    end: AwareDatetime,
    user: CurrentUser,
    bookings: BookingServiceDep,
) -> Availability:
    """Confirmed (busy) intervals of the resource overlapping [start, end), max 31 days."""
    return await bookings.availability(resource_id, start, end, viewer=user)
