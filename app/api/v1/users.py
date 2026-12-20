import uuid

from fastapi import APIRouter

from app.api.deps import AdminUser, CurrentUser, PaginationDep, UserServiceDep
from app.models.user import UserRole
from app.schemas.common import Page
from app.schemas.user import UserAdminUpdate, UserRead, UserUpdateMe

router = APIRouter(prefix="/users", tags=["users"])


@router.get("/me")
async def read_me(user: CurrentUser) -> UserRead:
    return UserRead.model_validate(user)


@router.patch("/me")
async def update_me(body: UserUpdateMe, user: CurrentUser, users: UserServiceDep) -> UserRead:
    return UserRead.model_validate(await users.update_me(user, body))


@router.get("")
async def list_users(
    _: AdminUser,
    users: UserServiceDep,
    page: PaginationDep,
    role: UserRole | None = None,
    is_active: bool | None = None,
) -> Page[UserRead]:
    return await users.list(role=role, is_active=is_active, limit=page.limit, offset=page.offset)


@router.get("/{user_id}")
async def get_user(user_id: uuid.UUID, _: AdminUser, users: UserServiceDep) -> UserRead:
    return UserRead.model_validate(await users.get(user_id))


@router.patch("/{user_id}")
async def admin_update_user(
    user_id: uuid.UUID, body: UserAdminUpdate, admin: AdminUser, users: UserServiceDep
) -> UserRead:
    return UserRead.model_validate(await users.admin_update(user_id, body, acting_admin=admin))
