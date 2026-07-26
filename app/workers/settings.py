"""arq worker configuration.

Mirrors the API's start-up: same settings object, same logging, same shared
``Database`` — so a job and a request see identical infrastructure.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, ClassVar

from arq.connections import RedisSettings
from arq.cron import CronJob

from app.core.config import get_settings
from app.core.database import Database
from app.core.db_role import assert_least_privilege
from app.core.logging import configure_logging, get_logger
from app.integrations.redis_cache import RedisCache
from app.models import TENANT_SCOPED_TABLES
from app.workers.context import CACHE_KEY, DATABASE_KEY, JobContext
from app.workers.tasks import check_dependencies

logger = get_logger("app.workers")


async def startup(ctx: JobContext) -> None:
    """Open the shared resources every job depends on."""
    settings = get_settings()
    configure_logging(settings)
    database = Database.from_settings(settings)

    # Same gate as the API: a worker running as the owner would bypass RLS just
    # as thoroughly, and jobs touch every tenant in turn.
    async with database.session() as session:
        await assert_least_privilege(session, TENANT_SCOPED_TABLES)

    ctx[DATABASE_KEY] = database
    ctx[CACHE_KEY] = RedisCache.from_settings(settings)
    logger.info("worker.startup", extra={"environment": settings.ENVIRONMENT.value})


async def shutdown(ctx: JobContext) -> None:
    """Dispose of the shared resources."""
    cache: RedisCache = ctx[CACHE_KEY]
    database: Database = ctx[DATABASE_KEY]
    await cache.close()
    await database.dispose()
    logger.info("worker.shutdown")


class WorkerSettings:
    """Entry point for ``arq app.workers.settings.WorkerSettings``."""

    functions: ClassVar[list[Callable[..., Any]]] = [check_dependencies]
    cron_jobs: ClassVar[list[CronJob]] = []
    redis_settings: ClassVar[RedisSettings] = RedisSettings.from_dsn(get_settings().redis_dsn)
    on_startup: ClassVar[Any] = startup
    on_shutdown: ClassVar[Any] = shutdown
    max_jobs: ClassVar[int] = 10
    job_timeout: ClassVar[int] = 300
    keep_result: ClassVar[int] = 3600
