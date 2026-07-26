"""Redis adapter implementing :class:`~app.integrations.protocols.CachePort`."""

from __future__ import annotations

from typing import Any, Self

from redis.asyncio import Redis

from app.core.config import Settings


class RedisCache:
    """Thin, fully async wrapper over ``redis.asyncio``.

    Keeps redis-py's API surface out of the rest of the codebase so that the
    client can be replaced (or faked in tests) without a ripple.
    """

    def __init__(self, client: Redis) -> None:
        self._client = client

    @classmethod
    def from_settings(cls, settings: Settings, *, timeout_seconds: float = 2.0) -> Self:
        """Build a cache client from application settings."""
        client: Redis = Redis.from_url(
            settings.redis_dsn,
            decode_responses=False,
            socket_timeout=timeout_seconds,
            socket_connect_timeout=timeout_seconds,
            health_check_interval=30,
        )
        return cls(client)

    async def ping(self) -> None:
        """Raise if Redis is unreachable."""
        await self._client.ping()

    async def get(self, key: str) -> bytes | None:
        """Return the stored value, or ``None`` when the key is absent."""
        value: Any = await self._client.get(key)
        if value is None:
            return None
        return bytes(value)

    async def set(self, key: str, value: bytes, *, ttl_seconds: int | None = None) -> None:
        """Store ``value`` under ``key``, optionally expiring after ``ttl_seconds``."""
        await self._client.set(key, value, ex=ttl_seconds)

    async def delete(self, key: str) -> None:
        """Remove ``key``; a no-op when it does not exist."""
        await self._client.delete(key)

    async def increment(self, key: str, *, ttl_seconds: int) -> int:
        """Atomically add one to ``key``, expiring the window on creation.

        ``INCR`` and ``EXPIRE`` go down as one pipeline so a crash between them
        cannot leave a counter with no expiry — which would be a permanent
        lockout for whoever that key belongs to. ``nx=True`` is what keeps the
        window anchored to the first request: without it every increment would
        push the deadline out, and a caller hammering the endpoint would hold
        the window open indefinitely while never being allowed through.
        """
        async with self._client.pipeline(transaction=True) as pipe:
            pipe.incr(key)
            pipe.expire(key, ttl_seconds, nx=True)
            results: list[Any] = await pipe.execute()
        return int(results[0])

    async def add_if_absent(self, key: str, value: bytes, *, ttl_seconds: int) -> bool:
        """``SET key value NX EX ttl`` — True when this caller was the one that set it."""
        stored: Any = await self._client.set(key, value, ex=ttl_seconds, nx=True)
        return stored is True

    async def close(self) -> None:
        """Close the connection pool."""
        await self._client.aclose()
