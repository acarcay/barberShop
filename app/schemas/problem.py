"""RFC 9457 problem details — documented in OpenAPI, emitted by the handlers."""

from __future__ import annotations

from typing import Any

from pydantic import ConfigDict, Field

from app.schemas.base import Schema


class ProblemDetail(Schema):
    """The error body every non-2xx response uses.

    Served as ``application/problem+json``. ``code``, ``request_id`` and any
    handler-specific members (such as ``errors``) are RFC 9457 extensions.
    """

    model_config = ConfigDict(extra="allow", frozen=True)

    type: str = Field(description="URI identifying the problem class.")
    title: str = Field(description="Short, human-readable summary.")
    status: int = Field(description="HTTP status code.")
    detail: str = Field(description="Explanation specific to this occurrence.")
    code: str = Field(description="Stable machine-readable error code.")
    instance: str | None = Field(default=None, description="Path that produced the problem.")
    request_id: str | None = Field(default=None, description="Correlates with the server logs.")


def problem_responses(*status_codes: int) -> dict[int | str, dict[str, Any]]:
    """Build an OpenAPI ``responses`` fragment for the given status codes."""
    return {
        status: {
            "model": ProblemDetail,
            "description": "Error",
            "content": {"application/problem+json": {}},
        }
        for status in status_codes
    }
