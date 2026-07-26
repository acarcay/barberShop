"""Rate limiting for the authentication surface.

Fixed windows, counted in Redis. Not a token bucket and not a sliding log: the
threat here is online guessing and free-SMS abuse, both of which a fixed window
bounds perfectly well. Its known weakness — up to ``2 × limit`` requests around a
window boundary — costs an attacker one extra burst and buys the implementation
a single atomic ``INCR``.

**Two keys per attempt, and both matter.** Keying on the identifier alone lets a
botnet spray one attempt each at a million accounts. Keying on the IP alone lets
anyone behind a shared NAT lock out their whole office, and lets an attacker with
a proxy pool bypass the limit entirely. Neither is sufficient; together they
bound both the per-account and the per-source attack.

Identifiers are hashed into the key rather than embedded. The limiter needs
equality, not the value, and an operator running ``KEYS`` in Redis should not be
reading a list of the email addresses and phone numbers that tried to sign in.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Final

from app.core.exceptions import RateLimitedError
from app.core.logging import get_logger
from app.integrations.protocols import CachePort

logger = get_logger("app.rate_limit")

_KEY: Final = "ratelimit:{bucket}:{digest}"

_TOO_MANY = "Too many attempts. Please wait before trying again."
"""One message for every bucket.

Naming the bucket that tripped would tell a caller which of their guesses was
close to something real.
"""


@dataclass(frozen=True, slots=True)
class RateLimit:
    """How many attempts are allowed in one window."""

    limit: int
    window_seconds: int

    def __post_init__(self) -> None:
        if self.limit < 1 or self.window_seconds < 1:
            msg = "A rate limit needs a positive allowance and window."
            raise ValueError(msg)


def _digest(identity: str) -> str:
    """Fold an identifier into a fixed-width, non-reversible key fragment.

    Truncated to 128 bits: this is a bucket label, so the only property needed is
    that distinct identifiers collide with negligible probability.
    """
    return hashlib.sha256(identity.casefold().encode()).hexdigest()[:32]


class RateLimiter:
    """Counts attempts and refuses once a bucket is full."""

    def __init__(self, cache: CachePort) -> None:
        self._cache = cache

    async def hit(self, *, bucket: str, identity: str, policy: RateLimit) -> int:
        """Count one attempt against ``identity``; raise once the window is full.

        Returns the running count so a caller can log how close to the limit an
        attempt was.

        Raises:
            RateLimitedError: when this attempt is over the allowance.
        """
        key = _KEY.format(bucket=bucket, digest=_digest(identity))
        count = await self._cache.increment(key, ttl_seconds=policy.window_seconds)

        if count > policy.limit:
            logger.warning(
                "rate_limit.exceeded",
                # The bucket and the count, never the identifier: this log line
                # would otherwise be a list of who is being attacked.
                extra={"bucket": bucket, "count": count, "limit": policy.limit},
            )
            raise RateLimitedError(
                _TOO_MANY,
                extra={"retry_after_seconds": policy.window_seconds},
            )
        return count

    async def hit_all(self, *, bucket: str, identities: tuple[str, ...], policy: RateLimit) -> None:
        """Count one attempt against several keys at once.

        Every identity is counted even after one of them trips, so a caller
        cannot avoid having their IP counted by choosing an identifier that is
        already blocked.
        """
        failure: RateLimitedError | None = None
        for identity in identities:
            try:
                await self.hit(bucket=bucket, identity=identity, policy=policy)
            except RateLimitedError as exc:
                failure = failure or exc
        if failure is not None:
            raise failure

    async def reset(self, *, bucket: str, identity: str) -> None:
        """Clear a bucket, e.g. after a sign-in that succeeded.

        Successful authentication is evidence the caller is who they say they
        are, so their failed-attempt history should not follow them into the next
        session.
        """
        await self._cache.delete(_KEY.format(bucket=bucket, digest=_digest(identity)))
