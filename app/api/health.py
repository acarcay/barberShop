"""Health endpoints.

Mounted at the root rather than under ``/api/v1`` because orchestrators probe a
fixed path and the contract must not move when the API version does.
"""

from __future__ import annotations

from fastapi import APIRouter, Response, status

from app import __version__
from app.core.dependencies import HealthServiceDep, SettingsDep
from app.schemas.health import HealthStatus, LivenessResponse, ReadinessResponse

router = APIRouter(tags=["health"])


@router.get(
    "/health",
    summary="Liveness probe",
    response_model=LivenessResponse,
    status_code=status.HTTP_200_OK,
)
async def liveness(settings: SettingsDep) -> LivenessResponse:
    """Report that the process is up.

    Touches no dependency on purpose: a failing database must not cause the
    orchestrator to restart an otherwise healthy container.
    """
    return LivenessResponse(
        status=HealthStatus.OK,
        service=settings.PROJECT_NAME,
        version=__version__,
        environment=settings.ENVIRONMENT.value,
    )


@router.get(
    "/health/ready",
    summary="Readiness probe",
    response_model=ReadinessResponse,
    responses={
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "model": ReadinessResponse,
            "description": "At least one dependency is unavailable.",
        }
    },
)
async def readiness(response: Response, health_service: HealthServiceDep) -> ReadinessResponse:
    """Report whether the process can serve traffic.

    Returns 503 with the same body shape when a dependency is down, so callers
    can see *which* one without parsing a different payload.
    """
    report = await health_service.check_readiness()
    if not report.ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return ReadinessResponse.from_report(report)
