"""Health endpoint behaviour."""

from __future__ import annotations

from fastapi import FastAPI
from httpx import AsyncClient

from app.core.dependencies import get_health_service
from app.services.health import HealthService
from tests.conftest import FakeProbe


async def test_liveness_is_ok_without_any_dependency(client: AsyncClient) -> None:
    response = await client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["environment"] == "test"
    assert body["version"]


async def test_readiness_reports_every_component(
    client: AsyncClient,
    healthy_probes: tuple[FakeProbe, FakeProbe],
) -> None:
    response = await client.get("/health/ready")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert {component["name"] for component in body["components"]} == {"database", "cache"}
    assert all(component["healthy"] for component in body["components"])
    assert all(probe.calls == 1 for probe in healthy_probes)


async def test_readiness_is_503_when_a_dependency_is_down(
    app: FastAPI, client: AsyncClient
) -> None:
    app.dependency_overrides[get_health_service] = lambda: HealthService(
        database=FakeProbe(fails=True), cache=FakeProbe()
    )

    response = await client.get("/health/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "degraded"
    failed = next(c for c in body["components"] if c["name"] == "database")
    assert failed["healthy"] is False
    assert failed["error"] == "ConnectionError"


async def test_readiness_never_leaks_the_dependency_error_message(
    app: FastAPI, client: AsyncClient
) -> None:
    app.dependency_overrides[get_health_service] = lambda: HealthService(
        database=FakeProbe(fails=True), cache=FakeProbe()
    )

    response = await client.get("/health/ready")

    assert "hunter2" not in response.text


async def test_readiness_times_out_a_hanging_probe(app: FastAPI, client: AsyncClient) -> None:
    app.dependency_overrides[get_health_service] = lambda: HealthService(
        database=FakeProbe(hangs=True), cache=FakeProbe(), timeout_seconds=0.05
    )

    response = await client.get("/health/ready")

    assert response.status_code == 503
    failed = next(c for c in response.json()["components"] if c["name"] == "database")
    assert failed["error"] == "TimeoutError"
