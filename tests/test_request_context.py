"""Request-id middleware and JSON log formatting."""

from __future__ import annotations

import json
import logging
from uuid import UUID, uuid4

from httpx import AsyncClient

from app.core.config import Settings
from app.core.context import request_id_var
from app.core.logging import JsonFormatter


async def test_every_response_carries_a_uuid_request_id(client: AsyncClient) -> None:
    response = await client.get("/health")

    request_id = response.headers["X-Request-ID"]
    assert UUID(request_id)


async def test_request_ids_are_unique_per_request(client: AsyncClient) -> None:
    first = await client.get("/health")
    second = await client.get("/health")

    assert first.headers["X-Request-ID"] != second.headers["X-Request-ID"]


async def test_a_valid_inbound_request_id_is_propagated(client: AsyncClient) -> None:
    inbound = str(uuid4())

    response = await client.get("/health", headers={"X-Request-ID": inbound})

    assert response.headers["X-Request-ID"] == inbound


async def test_a_forged_request_id_is_replaced(client: AsyncClient) -> None:
    response = await client.get("/health", headers={"X-Request-ID": "'; DROP TABLE bookings--"})

    assert response.headers["X-Request-ID"] != "'; DROP TABLE bookings--"
    assert UUID(response.headers["X-Request-ID"])


async def test_the_context_is_reset_after_the_request(client: AsyncClient) -> None:
    await client.get("/health")

    assert request_id_var.get() is None


def test_json_formatter_emits_one_object_per_line(settings: Settings) -> None:
    formatter = JsonFormatter(service="berber", environment="test")
    record = logging.LogRecord(
        name="app.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="booking.created",
        args=(),
        exc_info=None,
    )
    record.tenant_id = "salon-42"

    payload = json.loads(formatter.format(record))

    assert "\n" not in formatter.format(record)
    assert payload["message"] == "booking.created"
    assert payload["level"] == "INFO"
    assert payload["service"] == "berber"
    assert payload["tenant_id"] == "salon-42"
    assert "request_id" not in payload


def test_json_formatter_drops_uvicorns_ansi_duplicate() -> None:
    formatter = JsonFormatter(service="berber", environment="test")
    record = logging.LogRecord(
        name="uvicorn.error",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Started server process [7]",
        args=(),
        exc_info=None,
    )
    record.color_message = "Started server process [\x1b[36m%d\x1b[0m]"

    payload = json.loads(formatter.format(record))

    assert "color_message" not in payload


def test_json_formatter_keeps_turkish_readable() -> None:
    """Non-ASCII must survive as itself, not as \\uXXXX escapes."""
    formatter = JsonFormatter(service="berber", environment="test")
    record = logging.LogRecord(
        name="app.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="randevu.olusturuldu",
        args=(),
        exc_info=None,
    )
    record.service_name = "Saç kesimi"

    line = formatter.format(record)

    assert "Saç kesimi" in line
    assert "\\u" not in line
    assert json.loads(line)["service_name"] == "Saç kesimi"


def test_json_formatter_survives_exc_info_false() -> None:
    """`exc_info=False` must not blow up inside the formatter.

    logging leaves the bool on the record rather than converting it to None, so
    a `is not None` check would hand a bool to formatException. The exception
    is raised *while formatting*, which means logging drops the line and prints
    a "Logging error" to stderr — every 4xx would have been invisible.
    """
    formatter = JsonFormatter(service="berber", environment="test")
    record = logging.LogRecord(
        name="app.errors",
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg="request.failed",
        args=(),
        exc_info=None,
    )
    # Exactly what logging does with `exc_info=False`.
    record.exc_info = False  # type: ignore[assignment]

    payload = json.loads(formatter.format(record))

    assert payload["message"] == "request.failed"
    assert "exception" not in payload


def test_json_formatter_includes_the_active_request_id() -> None:
    formatter = JsonFormatter(service="berber", environment="test")
    record = logging.LogRecord(
        name="app.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="inside a request",
        args=(),
        exc_info=None,
    )

    token = request_id_var.set("11111111-2222-3333-4444-555555555555")
    try:
        payload = json.loads(formatter.format(record))
    finally:
        request_id_var.reset(token)

    assert payload["request_id"] == "11111111-2222-3333-4444-555555555555"
