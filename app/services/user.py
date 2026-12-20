import asyncio
import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import Clock, utcnow
from app.core.exceptions import (
    AuthenticationError,
    BusinessRuleError,
    ConflictError,
    NotFoundError,
)
from app.core.security import hash_password, verify_password
from app.models.user import User, UserRole
from app.repositories.refresh_token import RefreshTokenRepository
from app.repositories.user import UserRepository
from app.schemas.common import Page
from app.schemas.user import UserAdminUpdate, UserRead, UserUpdateMe


class UserService:
    def __init__(self, session: AsyncSession, *, clock: Clock = utcnow) -> None:
        self.session = session
        self.users = UserRepository(session)
        self.refresh_tokens = RefreshTokenRepository(session)
        self._now = clock

    async def create(
        self, *, email: str, password: str, full_name: str, role: UserRole = UserRole.USER
    ) -> User:
        email = email.lower()
        if await self.users.get_by_email(email) is not None:
            raise ConflictError("Email is already registered", code="email_taken")
        hashed = await asyncio.to_thread(hash_password, password)
        user = User(email=email, hashed_password=hashed, full_name=full_name, role=role)
        try:
            await self.users.add(user)
            await self.session.commit()
        except IntegrityError as exc:  # lost a race with a concurrent registration
            await self.session.rollback()
            raise ConflictError("Email is already registered", code="email_taken") from exc
        return user

    async def get(self, user_id: uuid.UUID) -> User:
        user = await self.users.get(user_id)
        if user is None:
            raise NotFoundError("User not found", code="user_not_found")
        return user

    async def list(
        self, *, role: UserRole | None, is_active: bool | None, limit: int, offset: int
    ) -> Page[UserRead]:
        items, total = await self.users.list(
            role=role, is_active=is_active, limit=limit, offset=offset
        )
        return Page[UserRead](
            items=[UserRead.model_validate(u) for u in items],
            total=total,
            limit=limit,
            offset=offset,
        )

    async def update_me(self, user: User, data: UserUpdateMe) -> User:
        if data.full_name is not None:
            user.full_name = data.full_name
        if data.password is not None:
            assert data.current_password is not None  # noqa: S101  # enforced by the schema
            ok = await asyncio.to_thread(
                verify_password, data.current_password, user.hashed_password
            )
            if not ok:
                raise AuthenticationError(
                    "Current password is incorrect", code="invalid_credentials"
                )
            user.hashed_password = await asyncio.to_thread(hash_password, data.password)
            # A password change signs the user out everywhere else.
            await self.refresh_tokens.revoke_all_for_user(user.id, now=self._now())
        await self.session.commit()
        return user

    async def admin_update(
        self, user_id: uuid.UUID, data: UserAdminUpdate, *, acting_admin: User
    ) -> User:
        user = await self.get(user_id)
        if user.id == acting_admin.id and (
            (data.role is not None and data.role != user.role)
            or (data.is_active is not None and not data.is_active)
        ):
            raise BusinessRuleError(
                "Admins cannot change their own role or deactivate themselves",
                code="self_modification_forbidden",
            )
        if data.role is not None:
            user.role = data.role
        if data.is_active is not None:
            user.is_active = data.is_active
            if not data.is_active:
                await self.refresh_tokens.revoke_all_for_user(user.id, now=self._now())
        await self.session.commit()
        return user
