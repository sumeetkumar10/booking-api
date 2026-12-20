from collections.abc import Sequence

from sqlalchemy import select

from app.models.resource import Resource
from app.repositories.base import BaseRepository


class ResourceRepository(BaseRepository[Resource]):
    model = Resource

    async def get_by_name(self, name: str) -> Resource | None:
        return await self.session.scalar(select(Resource).where(Resource.name == name))

    async def list(
        self, *, include_inactive: bool, limit: int, offset: int
    ) -> tuple[Sequence[Resource], int]:
        stmt = select(Resource).order_by(Resource.name, Resource.id)
        if not include_inactive:
            stmt = stmt.where(Resource.is_active.is_(True))
        return await self.paginate(stmt, limit=limit, offset=offset)
