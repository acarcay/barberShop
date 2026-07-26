"""Structured JSON logging.

One JSON object per line on stdout, which is what every log shipper wants. The
current request id is pulled from the context var rather than passed around, so
*every* log line emitted during a request carries it — including lines from
libraries that know nothing about our request scope.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any, Final

from app.core.config import Settings
from app.core.context import get_request_id

_BUILTIN_RECORD_ATTRS: Final[frozenset[str]] = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "taskName",
        "thread",
        "threadName",
    }
)

_IGNORED_EXTRAS: Final[frozenset[str]] = frozenset(
    {
        # uvicorn attaches an ANSI-escaped copy of every message; it is noise in
        # structured output.
        "color_message",
    }
)


class JsonFormatter(logging.Formatter):
    """Render log records as single-line JSON."""

    def __init__(self, *, service: str, environment: str) -> None:
        super().__init__()
        self._service = service
        self._environment = environment

    def format(self, record: logging.LogRecord) -> str:
        """Serialise ``record`` to a JSON line."""
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "service": self._service,
            "environment": self._environment,
        }

        request_id = get_request_id()
        if request_id is not None:
            payload["request_id"] = request_id

        # Anything passed via `extra=` lands in __dict__ and becomes a top-level field.
        for key, value in record.__dict__.items():
            if (
                key not in _BUILTIN_RECORD_ATTRS
                and key not in _IGNORED_EXTRAS
                and not key.startswith("_")
            ):
                payload[key] = value

        # Truthiness, not `is not None`. `logger.warning(..., exc_info=False)`
        # leaves the *bool* on the record rather than None, and formatException
        # would then subscript it — raising inside the formatter, which makes
        # logging swallow the line entirely. Every 4xx would have been logged
        # as a logging error instead of as an event.
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack"] = self.formatStack(record.stack_info)

        # ensure_ascii=False: JSON is UTF-8 by definition and every shipper
        # handles it. The default would render "giriş" as "giri\u015f", which
        # makes Turkish log lines unreadable and ungreppable.
        return json.dumps(payload, default=str, separators=(",", ":"), ensure_ascii=False)


def configure_logging(settings: Settings) -> None:
    """Install the JSON formatter on the root logger.

    Idempotent: safe to call from both the ASGI lifespan and a worker start-up.
    """
    handler = logging.StreamHandler(stream=sys.stdout)
    handler.setFormatter(
        JsonFormatter(service=settings.PROJECT_NAME, environment=settings.ENVIRONMENT.value)
    )

    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(settings.LOG_LEVEL)

    # Let library loggers propagate to root instead of writing their own format.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "sqlalchemy.engine", "arq"):
        library_logger = logging.getLogger(name)
        library_logger.handlers.clear()
        library_logger.propagate = True

    # Our request middleware emits a richer access line than uvicorn's.
    logging.getLogger("uvicorn.access").disabled = True


def get_logger(name: str) -> logging.Logger:
    """Return a module-scoped logger."""
    return logging.getLogger(name)
