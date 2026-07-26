"""Application factory and ASGI entrypoint.

Run with::

    uvicorn app.main:app --reload
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from starlette.middleware.cors import CORSMiddleware

from app import __version__
from app.api.health import router as health_router
from app.api.v1.router import api_router
from app.core.config import Settings, get_settings
from app.core.database import Database
from app.core.db_role import assert_least_privilege
from app.core.error_handlers import register_exception_handlers
from app.core.logging import configure_logging, get_logger
from app.core.middleware import RequestContextMiddleware
from app.integrations.redis_cache import RedisCache
from app.models import TENANT_SCOPED_TABLES

logger = get_logger("app.main")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Own the lifetime of every shared client.

    Connections are opened lazily but disposed deterministically, so a reload
    or a SIGTERM does not leak pooled sockets.
    """
    settings: Settings = app.state.settings
    database = Database.from_settings(settings)
    cache = RedisCache.from_settings(settings)
    app.state.database = database
    app.state.cache = cache

    # Before serving a single request: prove the database role cannot bypass
    # RLS. A misconfigured deployment fails here, loudly, rather than running
    # for months with the policies quietly inert.
    try:
        async with database.session() as session:
            await assert_least_privilege(session, TENANT_SCOPED_TABLES)
    except Exception:
        await cache.close()
        await database.dispose()
        raise

    logger.info(
        "app.startup",
        extra={"environment": settings.ENVIRONMENT.value, "version": __version__},
    )
    try:
        yield
    finally:
        await cache.close()
        await database.dispose()
        logger.info("app.shutdown")


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build a configured application instance."""
    settings = settings or get_settings()
    configure_logging(settings)

    app = FastAPI(
        title=settings.PROJECT_NAME,
        version=__version__,
        lifespan=lifespan,
        docs_url="/docs" if settings.docs_enabled else None,
        redoc_url="/redoc" if settings.docs_enabled else None,
        openapi_url="/openapi.json" if settings.docs_enabled else None,
    )
    app.state.settings = settings

    if settings.CORS_ORIGINS:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.CORS_ORIGINS,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
            expose_headers=[settings.REQUEST_ID_HEADER],
        )

    # Added last => outermost, so the request id is bound before anything else
    # runs and is still bound while exception handlers build their response.
    app.add_middleware(RequestContextMiddleware, header_name=settings.REQUEST_ID_HEADER)

    register_exception_handlers(app)

    app.include_router(health_router)
    app.include_router(api_router, prefix=settings.API_V1_PREFIX)

    return app


app = create_app()
