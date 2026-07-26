"""Exception handlers producing RFC 9457 ``application/problem+json`` responses.

This is the single place where an exception becomes an HTTP response. Four
handlers cover the whole surface:

* :class:`~app.core.exceptions.AppError` — expected failures raised by services.
* ``RequestValidationError`` — FastAPI/Pydantic request validation.
* ``HTTPException`` — raised by Starlette itself (404 routing, 405, …).
* ``Exception`` — anything left is a bug: logged with a traceback, reported as
  an opaque 500.
"""

from __future__ import annotations

from collections.abc import Mapping
from http import HTTPStatus
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.context import get_request_id
from app.core.exceptions import PROBLEM_TYPE_BASE, AppError
from app.core.logging import get_logger
from app.core.middleware import REQUEST_ID_SCOPE_KEY

logger = get_logger("app.errors")

PROBLEM_MEDIA_TYPE = "application/problem+json"

SERVER_ERROR_THRESHOLD = 500
"""Status at or above which a failure is logged as an error, not a warning."""


class ProblemResponse(JSONResponse):
    """A ``JSONResponse`` served with the problem+json media type."""

    media_type = PROBLEM_MEDIA_TYPE


def resolve_request_id(request: Request) -> str | None:
    """Return the current request id from the scope, falling back to the context var.

    The scope is authoritative because exception handlers invoked by
    ``ServerErrorMiddleware`` run after the context var has been reset.
    """
    scope_state = request.scope.get("state") or {}
    candidate = scope_state.get(REQUEST_ID_SCOPE_KEY)
    if isinstance(candidate, str):
        return candidate
    return get_request_id()


def build_problem(
    *,
    status: int,
    title: str,
    code: str,
    detail: str,
    instance: str | None = None,
    request_id: str | None = None,
    extra: Mapping[str, Any] | None = None,
) -> ProblemResponse:
    """Assemble an RFC 9457 problem document."""
    body: dict[str, Any] = {
        "type": f"{PROBLEM_TYPE_BASE}/{code}",
        "title": title,
        "status": status,
        "detail": detail,
        "code": code,
    }
    if instance is not None:
        body["instance"] = instance

    resolved_request_id = request_id if request_id is not None else get_request_id()
    if resolved_request_id is not None:
        body["request_id"] = resolved_request_id

    if extra:
        body.update(extra)

    return ProblemResponse(status_code=status, content=body)


async def app_error_handler(request: Request, exc: Exception) -> Response:
    """Map an :class:`AppError` onto its declared status and problem type."""
    if not isinstance(exc, AppError):  # pragma: no cover - defensive
        raise exc

    is_server_fault = exc.status_code >= SERVER_ERROR_THRESHOLD
    log = logger.error if is_server_fault else logger.warning
    log(
        "request.failed",
        extra={
            "error_code": exc.code,
            "http_status": exc.status_code,
            "http_path": request.url.path,
        },
        # None, not False: logging keeps a False on the record.
        exc_info=exc if is_server_fault else None,
    )
    return build_problem(
        status=exc.status_code,
        title=exc.title,
        code=exc.code,
        detail=exc.detail,
        instance=request.url.path,
        request_id=resolve_request_id(request),
        extra=exc.extra,
    )


async def validation_error_handler(request: Request, exc: Exception) -> Response:
    """Report request validation failures with a machine-readable ``errors`` list."""
    if not isinstance(exc, RequestValidationError):  # pragma: no cover - defensive
        raise exc

    errors = [
        {
            "location": list(error.get("loc", ())),
            "message": error.get("msg", ""),
            "type": error.get("type", ""),
        }
        for error in exc.errors()
    ]
    return build_problem(
        status=422,
        title="Unprocessable Entity",
        code="validation_error",
        detail="The request payload failed validation.",
        instance=request.url.path,
        request_id=resolve_request_id(request),
        extra={"errors": errors},
    )


async def http_exception_handler(request: Request, exc: Exception) -> Response:
    """Translate Starlette's own ``HTTPException`` into the same problem format."""
    if not isinstance(exc, StarletteHTTPException):  # pragma: no cover - defensive
        raise exc

    detail = exc.detail if isinstance(exc.detail, str) else "Request could not be completed."
    return build_problem(
        status=exc.status_code,
        title=_http_title(exc.status_code),
        code=f"http_{exc.status_code}",
        detail=detail,
        instance=request.url.path,
        request_id=resolve_request_id(request),
    )


async def unhandled_error_handler(request: Request, exc: Exception) -> Response:
    """Last resort: log the traceback, return an opaque 500."""
    request_id = resolve_request_id(request)
    details: dict[str, Any] = {
        "error_type": type(exc).__name__,
        "http_path": request.url.path,
        "http_method": request.method,
    }
    if request_id is not None:
        # Passed explicitly: this handler runs after the context var is reset,
        # and this log line is the only place the traceback exists.
        details["request_id"] = request_id

    logger.exception("request.unhandled_error", extra=details)

    return build_problem(
        status=500,
        title="Internal Server Error",
        code="internal_error",
        detail="An unexpected error occurred. Quote the request id when reporting this.",
        instance=request.url.path,
        request_id=request_id,
    )


def _http_title(status_code: int) -> str:
    try:
        return HTTPStatus(status_code).phrase
    except ValueError:  # pragma: no cover - non-standard status
        return "Error"


def register_exception_handlers(app: FastAPI) -> None:
    """Wire every handler onto ``app``."""
    app.add_exception_handler(AppError, app_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)
    app.add_exception_handler(Exception, unhandled_error_handler)
