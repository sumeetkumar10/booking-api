from operator import attrgetter
from typing import Annotated, Any

from fastapi import APIRouter, Depends, status
from fastapi.security import OAuth2PasswordRequestForm

from app.api.deps import AuthServiceDep, ClientKey, UserServiceDep, rate_limit_per_ip
from app.schemas.auth import RefreshRequest, RegisterRequest, TokenPair
from app.schemas.common import ErrorResponse
from app.schemas.user import UserRead

router = APIRouter(prefix="/auth", tags=["auth"])

_RATE_LIMITED: dict[int | str, dict[str, Any]] = {
    429: {"model": ErrorResponse, "description": "Too many requests"}
}


@router.post(
    "/register",
    status_code=status.HTTP_201_CREATED,
    responses={409: {"model": ErrorResponse}, **_RATE_LIMITED},
    dependencies=[Depends(rate_limit_per_ip("register", attrgetter("register_ip_rate_limit")))],
)
async def register(body: RegisterRequest, users: UserServiceDep) -> UserRead:
    user = await users.create(email=body.email, password=body.password, full_name=body.full_name)
    return UserRead.model_validate(user)


@router.post(
    "/login",
    responses={401: {"model": ErrorResponse}, 403: {"model": ErrorResponse}, **_RATE_LIMITED},
    dependencies=[Depends(rate_limit_per_ip("login", attrgetter("login_ip_rate_limit")))],
)
async def login(
    form: Annotated[OAuth2PasswordRequestForm, Depends()],
    auth: AuthServiceDep,
    client: ClientKey,
) -> TokenPair:
    """OAuth2 password flow: `username` is the user's email."""
    return await auth.login(form.username, form.password, client_key=client)


@router.post(
    "/refresh",
    responses={401: {"model": ErrorResponse}, **_RATE_LIMITED},
    dependencies=[Depends(rate_limit_per_ip("refresh", attrgetter("refresh_ip_rate_limit")))],
)
async def refresh(body: RefreshRequest, auth: AuthServiceDep) -> TokenPair:
    return await auth.refresh(body.refresh_token)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(body: RefreshRequest, auth: AuthServiceDep) -> None:
    await auth.logout(body.refresh_token)
