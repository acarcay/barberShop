"""Every failure path must produce an RFC 9457 document and leak nothing."""

from __future__ import annotations

from fastapi import FastAPI
from httpx import AsyncClient
from pydantic import BaseModel

from app.core.error_handlers import PROBLEM_MEDIA_TYPE
from app.core.exceptions import ConflictError, NotFoundError


class _Payload(BaseModel):
    quantity: int


def _install_failing_routes(app: FastAPI) -> None:
    @app.get("/_test/not-found")
    async def not_found() -> None:
        raise NotFoundError("No such barbershop.")

    @app.get("/_test/conflict")
    async def conflict() -> None:
        raise ConflictError("That slot is already booked.", extra={"slot_id": "abc"})

    @app.get("/_test/boom")
    async def boom() -> None:
        msg = "SECRET internal detail: password=hunter2"
        raise RuntimeError(msg)

    @app.post("/_test/echo")
    async def echo(payload: _Payload) -> _Payload:
        return payload


async def test_app_error_becomes_problem_json(app: FastAPI, client: AsyncClient) -> None:
    _install_failing_routes(app)

    response = await client.get("/_test/not-found")

    assert response.status_code == 404
    assert response.headers["content-type"].startswith(PROBLEM_MEDIA_TYPE)
    body = response.json()
    assert body["title"] == "Not Found"
    assert body["code"] == "not_found"
    assert body["status"] == 404
    assert body["detail"] == "No such barbershop."
    assert body["instance"] == "/_test/not-found"
    assert body["type"].endswith("/not_found")
    assert body["request_id"] == response.headers["X-Request-ID"]


async def test_app_error_extras_are_included(app: FastAPI, client: AsyncClient) -> None:
    _install_failing_routes(app)

    response = await client.get("/_test/conflict")

    assert response.status_code == 409
    assert response.json()["slot_id"] == "abc"


async def test_unhandled_exception_is_opaque(app: FastAPI, tolerant_client: AsyncClient) -> None:
    _install_failing_routes(app)

    response = await tolerant_client.get("/_test/boom")

    assert response.status_code == 500
    body = response.json()
    assert body["code"] == "internal_error"
    assert "hunter2" not in response.text
    assert "Traceback" not in response.text
    assert "RuntimeError" not in response.text
    assert body["request_id"]


async def test_validation_error_lists_field_problems(app: FastAPI, client: AsyncClient) -> None:
    _install_failing_routes(app)

    response = await client.post("/_test/echo", json={"quantity": "not-a-number"})

    assert response.status_code == 422
    assert response.headers["content-type"].startswith(PROBLEM_MEDIA_TYPE)
    body = response.json()
    assert body["code"] == "validation_error"
    assert body["errors"][0]["location"] == ["body", "quantity"]


async def test_unknown_route_is_problem_json(client: AsyncClient) -> None:
    response = await client.get("/definitely-not-a-route")

    assert response.status_code == 404
    assert response.headers["content-type"].startswith(PROBLEM_MEDIA_TYPE)
    assert response.json()["code"] == "http_404"
