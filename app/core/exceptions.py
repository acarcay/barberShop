"""Application error hierarchy.

Every expected failure in the system is an :class:`AppError`. Services raise
them without knowing anything about HTTP; the API layer's exception handlers
turn them into RFC 9457 ``application/problem+json`` responses.

Anything that is *not* an ``AppError`` is a bug: it is logged with a traceback
server-side and reported to the client as a bare 500 with no internals.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, ClassVar

PROBLEM_TYPE_BASE = "https://berber.dev/problems"


class AppError(Exception):
    """Base class for all expected, client-reportable failures."""

    status_code: ClassVar[int] = 500
    code: ClassVar[str] = "internal_error"
    title: ClassVar[str] = "Internal Server Error"
    default_detail: ClassVar[str] = "An unexpected error occurred."

    def __init__(
        self,
        detail: str | None = None,
        *,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        self.detail = detail or self.default_detail
        self.extra: Mapping[str, Any] = dict(extra or {})
        super().__init__(self.detail)

    @property
    def type_uri(self) -> str:
        """Stable, dereferenceable identifier for this problem class."""
        return f"{PROBLEM_TYPE_BASE}/{self.code}"

    def __repr__(self) -> str:
        return f"{type(self).__name__}(code={self.code!r}, detail={self.detail!r})"


class BadRequestError(AppError):
    """The request itself is malformed."""

    status_code = 400
    code = "bad_request"
    title = "Bad Request"
    default_detail = "The request could not be understood."


class UnauthorizedError(AppError):
    """Authentication is missing or invalid."""

    status_code = 401
    code = "unauthorized"
    title = "Unauthorized"
    default_detail = "Authentication credentials were missing or invalid."


class ForbiddenError(AppError):
    """Authenticated, but not allowed — including cross-tenant access."""

    status_code = 403
    code = "forbidden"
    title = "Forbidden"
    default_detail = "You do not have permission to perform this action."


class NotFoundError(AppError):
    """The requested resource does not exist (or is not visible to this tenant)."""

    status_code = 404
    code = "not_found"
    title = "Not Found"
    default_detail = "The requested resource was not found."


class ConflictError(AppError):
    """The request conflicts with current state, e.g. a double booking."""

    status_code = 409
    code = "conflict"
    title = "Conflict"
    default_detail = "The request conflicts with the current state of the resource."


class UnprocessableError(AppError):
    """Well-formed request that violates a business rule."""

    status_code = 422
    code = "unprocessable_entity"
    title = "Unprocessable Entity"
    default_detail = "The request was well-formed but could not be processed."


class RateLimitedError(AppError):
    """Too many requests."""

    status_code = 429
    code = "rate_limited"
    title = "Too Many Requests"
    default_detail = "Rate limit exceeded. Please retry later."


class ServiceUnavailableError(AppError):
    """A dependency the request needs is unavailable."""

    status_code = 503
    code = "service_unavailable"
    title = "Service Unavailable"
    default_detail = "A required dependency is currently unavailable."
