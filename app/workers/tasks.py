"""Job definitions.

Jobs are thin: they open a unit of work and delegate to a service, exactly like
a router does. No business logic lives in this module.
"""

from __future__ import annotations

from app.core.logging import get_logger
from app.repositories.health import HealthRepository
from app.services.health import HealthService
from app.workers.context import JobContext, get_cache, get_database

logger = get_logger("app.workers")


async def check_dependencies(ctx: JobContext) -> bool:
    """Probe the worker's own dependencies. Doubles as the scaffold's smoke job."""
    database = get_database(ctx)
    async with database.session() as session:
        service = HealthService(database=HealthRepository(session), cache=get_cache(ctx))
        report = await service.check_readiness()

    logger.info(
        "worker.dependencies_checked",
        extra={"ready": report.ready, "components": [c.name for c in report.components]},
    )
    return report.ready
