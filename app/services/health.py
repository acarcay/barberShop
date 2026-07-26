"""Readiness checks.

Depends on the :class:`~app.integrations.protocols.Pingable` port, not on the
repository or the Redis client, so the API layer decides what gets probed and
tests can substitute fakes without a database.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

from app.core.logging import get_logger
from app.integrations.protocols import Pingable

logger = get_logger("app.health")

DEFAULT_TIMEOUT_SECONDS = 2.0


@dataclass(frozen=True, slots=True)
class ComponentHealth:
    """Outcome of probing one dependency."""

    name: str
    healthy: bool
    latency_ms: float
    error: str | None = None


@dataclass(frozen=True, slots=True)
class ReadinessReport:
    """Aggregate readiness across all probed dependencies."""

    components: tuple[ComponentHealth, ...]

    @property
    def ready(self) -> bool:
        """True only when every dependency answered."""
        return all(component.healthy for component in self.components)


class HealthService:
    """Probes the dependencies a request needs before traffic is routed here."""

    def __init__(
        self,
        *,
        database: Pingable,
        cache: Pingable,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._probes: tuple[tuple[str, Pingable], ...] = (
            ("database", database),
            ("cache", cache),
        )
        self._timeout_seconds = timeout_seconds

    async def check_readiness(self) -> ReadinessReport:
        """Probe every dependency concurrently and summarise the result."""
        components = await asyncio.gather(
            *(self._probe(name, target) for name, target in self._probes)
        )
        return ReadinessReport(components=tuple(components))

    async def _probe(self, name: str, target: Pingable) -> ComponentHealth:
        started = time.perf_counter()
        try:
            async with asyncio.timeout(self._timeout_seconds):
                await target.ping()
        except Exception as exc:
            # The exception type is reported; the message stays server-side
            # because dependency errors routinely embed hosts and credentials.
            logger.warning(
                "health.component_unavailable",
                extra={"component": name, "error_type": type(exc).__name__},
                exc_info=exc,
            )
            return ComponentHealth(
                name=name,
                healthy=False,
                latency_ms=_elapsed_ms(started),
                error=type(exc).__name__,
            )
        return ComponentHealth(name=name, healthy=True, latency_ms=_elapsed_ms(started))


def _elapsed_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 2)
