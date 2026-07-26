"""Per-request ambient context.

Kept in its own module so that logging, middleware and error handling can all
read the current request id without importing each other.
"""

from __future__ import annotations

from contextvars import ContextVar, Token

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)


def get_request_id() -> str | None:
    """Return the current request id, or ``None`` outside a request."""
    return request_id_var.get()


def set_request_id(request_id: str) -> Token[str | None]:
    """Bind ``request_id`` to the current context; pass the token to :func:`reset_request_id`."""
    return request_id_var.set(request_id)


def reset_request_id(token: Token[str | None]) -> None:
    """Restore the request id that was bound before ``token`` was issued."""
    request_id_var.reset(token)
