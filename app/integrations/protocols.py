"""Ports: the interfaces inner layers are allowed to depend on.

These are structural (``Protocol``) rather than nominal, so an implementation
never has to import this module — including test fakes.
"""

from __future__ import annotations

import json as _json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class Pingable(Protocol):
    """Anything a readiness probe can poke."""

    async def ping(self) -> None:
        """Raise if the dependency is not reachable."""
        ...


@runtime_checkable
class CachePort(Pingable, Protocol):
    """Key/value store with expiry, and the two atomic operations security needs.

    ``get``/``set``/``delete`` are enough for caching. They are *not* enough for
    rate limiting or for spending a token exactly once: both are
    read-modify-write cycles, and two concurrent requests interleaving one is
    precisely the case that has to hold. Hence :meth:`increment` and
    :meth:`add_if_absent`, which push the atomicity down to the store.
    """

    async def get(self, key: str) -> bytes | None:
        """Return the stored value, or ``None`` when the key is absent."""
        ...

    async def set(self, key: str, value: bytes, *, ttl_seconds: int | None = None) -> None:
        """Store ``value`` under ``key``, optionally expiring after ``ttl_seconds``."""
        ...

    async def delete(self, key: str) -> None:
        """Remove ``key``; a no-op when it does not exist."""
        ...

    async def increment(self, key: str, *, ttl_seconds: int) -> int:
        """Atomically add one to ``key`` and return the new value.

        The TTL is applied only when the key is created, so a fixed window
        expires a fixed time after its *first* request. Refreshing it on every
        increment would let sustained traffic hold a window open forever.
        """
        ...

    async def add_if_absent(self, key: str, value: bytes, *, ttl_seconds: int) -> bool:
        """Store ``value`` only if ``key`` does not exist; report whether it was stored.

        The single-winner primitive. Exactly one caller of a concurrent set gets
        ``True``, which is what makes "spend this token once" decidable without a
        lock.
        """
        ...

    async def close(self) -> None:
        """Release the underlying connections."""
        ...


@dataclass(frozen=True, slots=True)
class HttpResponse:
    """Transport-agnostic HTTP response."""

    status_code: int
    content: bytes
    headers: Mapping[str, str] = field(default_factory=dict)

    @property
    def is_success(self) -> bool:
        """True for 2xx responses."""
        return 200 <= self.status_code < 300  # noqa: PLR2004

    def json(self) -> Any:
        """Parse the body as JSON."""
        return _json.loads(self.content)


@runtime_checkable
class NotificationSenderPort(Protocol):
    """Outbound messages to a person: one-time codes, reset links, reminders.

    One port rather than one per channel. The call sites care about *reaching the
    customer*, not about which wire it goes down, and every channel needs the
    same three things — an address, a body, and a provider id to correlate a
    delivery webhook back to a ``notification_log`` row.

    ``recipient`` is a phone number in E.164 for SMS and WhatsApp, an email
    address for email. The adapter validates its own channel; nothing upstream
    should be branching on the format.
    """

    async def send(
        self,
        *,
        channel: str,
        recipient: str,
        body: str,
        subject: str | None = None,
    ) -> str | None:
        """Deliver ``body`` to ``recipient``; return the provider's message id.

        ``subject`` is meaningful for email and ignored elsewhere. Providers that
        supply no message id return ``None``.
        """
        ...


@runtime_checkable
class HttpClientPort(Protocol):
    """Outbound HTTP, used by third-party integrations (payments, SMS, calendars)."""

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
        """Perform a request and return the response."""
        ...

    async def close(self) -> None:
        """Release the underlying connection pool."""
        ...
