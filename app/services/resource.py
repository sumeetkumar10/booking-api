import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, NotFoundError
from app.models.resource import Resource
from app.models.user import User
from app.repositories.resource import ResourceRepository
from app.schemas.common import Page
from app.schemas.resource import ResourceCreate, ResourceRead, ResourceUpdate


class ResourceService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.resources = ResourceRepository(session)

    async def get_visible(self, resource_id: uuid.UUID, *, viewer: User) -> Resource:
        """Inactive resources are only visible to admins."""
        resource = await self.resources.get(resource_id)
        if resource is None or (not resource.is_active and not viewer.is_admin):
            raise NotFoundError("Resource not found", code="resource_not_found")
        return resource

    async def list(
        self, *, viewer: User, include_inactive: bool, limit: int, offset: int
    ) -> Page[ResourceRead]:
        items, total = await self.resources.list(
            include_inactive=include_inactive and viewer.is_admin, limit=limit, offset=offset
        )
        return Page[ResourceRead](
            items=[ResourceRead.model_validate(r) for r in items],
            total=total,
            limit=limit,
            offset=offset,
        )

    async def create(self, data: ResourceCreate) -> Resource:
        await self._ensure_name_free(data.name)
        resource = Resource(name=data.name, description=data.description)
        await self.resources.add(resource)
        await self._commit()
        return resource

    async def update(self, resource_id: uuid.UUID, data: ResourceUpdate) -> Resource:
        resource = await self._get(resource_id)
        if data.name is not None and data.name != resource.name:
            await self._ensure_name_free(data.name)
        for field, value in data.model_dump(exclude_unset=True, exclude_none=True).items():
            setattr(resource, field, value)
        if "description" in data.model_fields_set and data.description is None:
            resource.description = None
        await self._commit()
        return resource

    async def deactivate(self, resource_id: uuid.UUID) -> None:
        """Soft delete: keeps booking history intact and blocks new bookings."""
        resource = await self._get(resource_id)
        resource.is_active = False
        await self.session.commit()

    async def _get(self, resource_id: uuid.UUID) -> Resource:
        resource = await self.resources.get(resource_id)
        if resource is None:
            raise NotFoundError("Resource not found", code="resource_not_found")
        return resource

    async def _ensure_name_free(self, name: str) -> None:
        if await self.resources.get_by_name(name) is not None:
            raise ConflictError("A resource with this name already exists", code="name_taken")

    async def _commit(self) -> None:
        try:
            await self.session.commit()
        except IntegrityError as exc:  # concurrent create/rename with the same name
            await self.session.rollback()
            raise ConflictError(
                "A resource with this name already exists", code="name_taken"
            ) from exc
