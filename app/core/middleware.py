"""Pure-ASGI request context middleware.

Written against the raw ASGI interface rather than ``BaseHTTPMiddleware`` so it
stays out of the way of streaming responses and background tasks, and so the
request id is bound before *any* other middleware runs.

Responsibilities:
    1. Assign a UUID request id (honouring a well-formed inbound one so that
       ids survive across service hops behind a trusted gateway).
    2. Bind it to the context var read by :mod:`app.core.logging`.
    3. Echo it back in the ``X-Request-ID`` response header.
    4. Emit one structured access log line per request.
"""

from __future__ import annotations

import time
from uuid import UUID, uuid4

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.context import reset_request_id, set_request_id
from app.core.logging import get_logger

logger = get_logger("app.access")

REQUEST_ID_SCOPE_KEY = "request_id"
"""Key under ``scope["state"]``, readable as ``request.state.request_id``."""


class RequestContextMiddleware:
    """Bind a request id to the context and log request completion."""

    def __init__(self, app: ASGIApp, *, header_name: str = "X-Request-ID") -> None:
        self.app = app
        self.header_name = header_name

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Handle one ASGI event stream."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = _coerce_request_id(Headers(scope=scope).get(self.header_name))
        token = set_request_id(request_id)
        # Also published on the scope: Starlette's ServerErrorMiddleware sits
        # *outside* this middleware, so by the time it renders a 500 the context
        # var has already been reset. `request.state.request_id` still works.
        scope.setdefault("state", {})
        scope["state"][REQUEST_ID_SCOPE_KEY] = request_id
        started = time.perf_counter()
        status_code = 500  # overwritten unless the app dies before responding

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                MutableHeaders(scope=message)[self.header_name] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            logger.info(
                "request.completed",
                extra={
                    "http_method": scope.get("method", ""),
                    "http_path": scope.get("path", ""),
                    "http_status": status_code,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                    "client_ip": _client_ip(scope),
                },
            )
            reset_request_id(token)


def _coerce_request_id(inbound: str | None) -> str:
    """Reuse an inbound id only if it is a real UUID — never trust it verbatim."""
    if inbound is not None:
        try:
            return str(UUID(inbound))
        except ValueError:
            pass
    return str(uuid4())


def _client_ip(scope: Scope) -> str | None:
    client = scope.get("client")
    if client is None:
        return None
    host, _port = client
    return str(host)
