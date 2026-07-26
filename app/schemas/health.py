"""Health endpoint payloads."""

from __future__ import annotations

from enum import StrEnum
from typing import Self

from pydantic import Field

from app.schemas.base import Schema
from app.services.health import ReadinessReport


class HealthStatus(StrEnum):
    """Coarse status shared by both health endpoints."""

    OK = "ok"
    DEGRADED = "degraded"


class LivenessResponse(Schema):
    """Answer to "is this process alive?" — deliberately checks nothing else."""

    status: HealthStatus = HealthStatus.OK
    service: str
    version: str
    environment: str


class ComponentStatus(Schema):
    """Per-dependency readiness detail."""

    name: str
    healthy: bool
    latency_ms: float
    error: str | None = Field(
        default=None,
        description="Exception type when the probe failed; never the raw message.",
    )


class ReadinessResponse(Schema):
    """Answer to "can this process serve traffic?"."""

    status: HealthStatus
    components: list[ComponentStatus]

    @classmethod
    def from_report(cls, report: ReadinessReport) -> Self:
        """Map the service-layer report onto the wire format."""
        return cls(
            status=HealthStatus.OK if report.ready else HealthStatus.DEGRADED,
            components=[
                ComponentStatus(
                    name=component.name,
                    healthy=component.healthy,
                    latency_ms=component.latency_ms,
                    error=component.error,
                )
                for component in report.components
            ],
        )
