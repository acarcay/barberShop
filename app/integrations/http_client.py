"""httpx adapter implementing :class:`~app.integrations.protocols.HttpClientPort`.

A single long-lived client is created at start-up and shared: connection reuse
matters, and creating a client per call is a classic production footgun.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Self

import httpx

from app.core.exceptions import ServiceUnavailableError
from app.core.logging import get_logger
from app.integrations.protocols import HttpResponse

logger = get_logger("app.http")

DEFAULT_TIMEOUT_SECONDS = 10.0


class HttpxClient:
    """Async HTTP client with a shared connection pool."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    @classmethod
    def create(
        cls,
        *,
        base_url: str = "",
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_connections: int = 100,
    ) -> Self:
        """Build a client with sane pool and timeout defaults."""
        return cls(
            httpx.AsyncClient(
                base_url=base_url,
                timeout=httpx.Timeout(timeout_seconds),
                limits=httpx.Limits(max_connections=max_connections),
                follow_redirects=True,
            )
        )

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
        json: Any | None = None,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
    ) -> HttpResponse:
        """Perform a request, translating transport failures into ``AppError``."""
        try:
            response = await self._client.request(
                method,
                url,
                params=dict(params) if params else None,
                json=json,
                headers=dict(headers) if headers else None,
                timeout=timeout_seconds
                if timeout_seconds is not None
                else httpx.USE_CLIENT_DEFAULT,
            )
        except httpx.HTTPError as exc:
            logger.warning(
                "http.request_failed",
                extra={"http_method": method, "target_url": url, "error_type": type(exc).__name__},
            )
            raise ServiceUnavailableError("An upstream service could not be reached.") from exc

        return HttpResponse(
            status_code=response.status_code,
            content=response.content,
            headers=dict(response.headers),
        )

    async def close(self) -> None:
        """Close the connection pool."""
        await self._client.aclose()
