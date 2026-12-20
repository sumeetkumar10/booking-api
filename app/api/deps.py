import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Annotated

from fastapi import Depends, Query, Request
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.exceptions import AuthenticationError, PermissionDeniedError, RateLimitedError
from app.core.rate_limit import RateLimit, RateLimitStore, client_key
from app.core.security import decode_access_token
from app.models.user import User
from app.repositories.user import UserRepository
from app.services.auth import AuthService
from app.services.booking import BookingService
from app.services.resource import ResourceService
from app.services.user import UserService

logger = logging.getLogger(__name__)

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login", auto_error=False)


def get_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


async def get_db(request: Request) -> AsyncIterator[AsyncSession]:
    sessionmaker: async_sessionmaker[AsyncSession] = request.app.state.sessionmaker
    async with sessionmaker() as session:
        yield session


def get_rate_limiter(request: Request) -> RateLimitStore:
    limiter: RateLimitStore = request.app.state.rate_limiter
    return limiter


AppSettings = Annotated[Settings, Depends(get_settings)]
DbSession = Annotated[AsyncSession, Depends(get_db)]
RateLimiter = Annotated[RateLimitStore, Depends(get_rate_limiter)]


def get_client_key(request: Request, settings: AppSettings) -> str | None:
    """The rate-limit key for the client: its IP, with IPv6 grouped by network prefix.

    The address is the peer as uvicorn's proxy-headers handling resolved it.
    X-Forwarded-For is deliberately not read here: any client can send it. Uvicorn only
    applies it for proxies listed in FORWARDED_ALLOW_IPS.

    None when the server gave no client address. Per-IP limits are then skipped rather than
    putting every such request into one shared bucket; a warning is logged once per app.
    """
    host = request.client.host if request.client else None
    if host is None and not getattr(request.app.state, "missing_client_warned", False):
        request.app.state.missing_client_warned = True
        logger.warning(
            "Request without a client address: per-IP rate limits are skipped for such"
            " requests. Check the ASGI server and proxy setup."
        )
    return client_key(host, ipv6_prefix=settings.rate_limit_ipv6_prefix)


ClientKey = Annotated[str | None, Depends(get_client_key)]


def rate_limit_per_ip(
    scope: str, rule: Callable[[Settings], RateLimit]
) -> Callable[..., Awaitable[None]]:
    """A route dependency that allows ``rule(settings)`` requests per client IP."""

    async def dependency(settings: AppSettings, limiter: RateLimiter, client: ClientKey) -> None:
        if not settings.rate_limit_enabled or client is None:
            return
        decision = await limiter.hit(f"{scope}:ip", client, rule(settings))
        if not decision.allowed:
            raise RateLimitedError(
                "Too many requests, try again later", retry_after=decision.retry_after
            )

    return dependency


async def get_current_user(
    db: DbSession,
    settings: AppSettings,
    token: Annotated[str | None, Depends(oauth2_scheme)],
) -> User:
    if not token:
        raise AuthenticationError("Not authenticated", code="not_authenticated")
    payload = decode_access_token(token, settings)
    # The DB, not the token, is the source of truth for role and active status.
    user = await UserRepository(db).get(payload.user_id)
    if user is None or not user.is_active:
        raise AuthenticationError("Could not validate credentials", code="invalid_token")
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


async def require_admin(user: CurrentUser) -> User:
    if not user.is_admin:
        raise PermissionDeniedError("Admin privileges required", code="admin_required")
    return user


AdminUser = Annotated[User, Depends(require_admin)]


class Pagination:
    def __init__(
        self,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> None:
        self.limit = limit
        self.offset = offset


PaginationDep = Annotated[Pagination, Depends()]


def get_auth_service(db: DbSession, settings: AppSettings, limiter: RateLimiter) -> AuthService:
    return AuthService(db, settings, rate_limiter=limiter)


def get_user_service(db: DbSession) -> UserService:
    return UserService(db)


AuthServiceDep = Annotated[AuthService, Depends(get_auth_service)]
UserServiceDep = Annotated[UserService, Depends(get_user_service)]


def get_resource_service(db: DbSession) -> ResourceService:
    return ResourceService(db)


ResourceServiceDep = Annotated[ResourceService, Depends(get_resource_service)]


def get_booking_service(db: DbSession, settings: AppSettings) -> BookingService:
    return BookingService(db, settings)


BookingServiceDep = Annotated[BookingService, Depends(get_booking_service)]
