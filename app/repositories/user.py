from collections.abc import Sequence

from sqlalchemy import select

from app.models.user import User, UserRole
from app.repositories.base import BaseRepository


class UserRepository(BaseRepository[User]):
    model = User

    async def get_by_email(self, email: str) -> User | None:
        return await self.session.scalar(select(User).where(User.email == email.lower()))

    async def list(
        self,
        *,
        role: UserRole | None = None,
        is_active: bool | None = None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[User], int]:
        stmt = select(User).order_by(User.created_at, User.id)
        if role is not None:
            stmt = stmt.where(User.role == role)
        if is_active is not None:
            stmt = stmt.where(User.is_active.is_(is_active))
        return await self.paginate(stmt, limit=limit, offset=offset)
