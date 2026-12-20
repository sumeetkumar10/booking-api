import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import health
from app.api.errors import register_exception_handlers
from app.api.v1.router import api_router
from app.core.body_limit import BodySizeLimitMiddleware
from app.core.config import Environment, Settings, get_settings
from app.core.logging import configure_logging
from app.core.rate_limit import InMemoryRateLimitStore
from app.db.session import create_engine, create_sessionmaker

logger = logging.getLogger(__name__)


def warn_if_proxy_not_trusted(settings: Settings) -> None:
    """Warn when production rate limits may see every client as the proxy's IP.

    Uvicorn reads FORWARDED_ALLOW_IPS from the process environment (not from .env), so
    that is what is checked here. Without it uvicorn trusts only 127.0.0.1: behind a
    proxy on another host or container, all clients would share one per-IP bucket.
    """
    if settings.environment != Environment.PRODUCTION or not settings.rate_limit_enabled:
        return
    if not os.environ.get("FORWARDED_ALLOW_IPS"):
        logger.warning(
            "FORWARDED_ALLOW_IPS is not set. Behind a reverse proxy or load balancer, every"
            " client will appear as the proxy's IP and share one per-IP rate limit. Set it"
            " to the proxy's address, or ignore this if clients connect directly."
        )


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings)
    warn_if_proxy_not_trusted(settings)
    engine = create_engine(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await engine.dispose()

    # Production hides the interactive docs and the schema they are built from.
    docs = settings.docs_enabled
    app = FastAPI(
        title=settings.project_name,
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.sessionmaker = create_sessionmaker(engine)
    app.state.rate_limiter = InMemoryRateLimitStore(
        max_keys_per_scope=settings.rate_limit_max_keys_per_scope
    )

    # Added before CORS so it runs inside it: browsers can still read the 413.
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_request_body_bytes)
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    register_exception_handlers(app)
    app.include_router(health.router)
    app.include_router(api_router, prefix=settings.api_v1_prefix)
    return app
