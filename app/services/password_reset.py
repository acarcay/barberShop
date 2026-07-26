"""Password-reset tokens.

A reset token is a bearer credential that changes a password, which makes it
strictly more powerful than the password it replaces. Three properties follow,
and all three are enforced here rather than left to the caller:

**Short-lived.** One hour. Long enough to find the email, short enough that a
link sitting in a forwarded thread or a shared inbox stops being a key.

**Single use.** Consumption is atomic, via the same ``add_if_absent`` marker the
session store uses for rotation. A non-atomic check-then-delete would let two
concurrent submissions of one link both succeed — harmless with the same new
password, and a race worth not having with different ones.

**Stored hashed.** The token has 256 bits of entropy and the store holds only its
SHA-256, so a Redis dump is not a set of live account-takeover links.

Kept in Redis for the same reason one-time codes are: the TTL *is* the policy,
and a reset token that outlives its window has no reason to exist in a durable
store afterwards.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final
from uuid import UUID

from app.core.logging import get_logger
from app.core.security import generate_opaque_token, hash_opaque_token
from app.integrations.protocols import CachePort

logger = get_logger("app.password_reset")

_TOKEN_KEY: Final = "pwreset:token:{token_hash}"  # noqa: S105 - a key template
_SPENT_KEY: Final = "pwreset:spent:{token_hash}"

DEFAULT_TTL_SECONDS: Final = 3600


@dataclass(frozen=True, slots=True)
class ResetToken:
    """A minted reset token and the user it will act on."""

    token: str
    user_id: UUID


class PasswordResetTokens:
    """Mints and consumes single-use password-reset tokens."""

    def __init__(self, *, cache: CachePort, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> None:
        self._cache = cache
        self._ttl = ttl_seconds

    @property
    def ttl_seconds(self) -> int:
        """How long a minted token stays usable."""
        return self._ttl

    async def issue(self, user_id: UUID) -> ResetToken:
        """Mint a reset token for ``user_id``.

        Deliberately does not invalidate any token issued earlier. Someone who
        clicks "forgot password" twice should not find the link from the first
        email dead — that reads as a broken product, and both links expire on
        their own within the hour either way.
        """
        token = generate_opaque_token()
        await self._cache.set(
            _TOKEN_KEY.format(token_hash=hash_opaque_token(token)),
            str(user_id).encode(),
            ttl_seconds=self._ttl,
        )
        logger.info("password_reset.issued", extra={"user_id": str(user_id)})
        return ResetToken(token=token, user_id=user_id)

    async def consume(self, token: str) -> UUID | None:
        """Spend ``token`` and return whose password it may change.

        Returns ``None`` for a token that is unknown, expired, or already spent —
        the caller has no legitimate need to tell those apart, and reporting them
        differently would confirm that a given token was once real.
        """
        token_hash = hash_opaque_token(token)
        raw = await self._cache.get(_TOKEN_KEY.format(token_hash=token_hash))
        if raw is None:
            return None

        # The atomic step: exactly one caller creates the marker and proceeds.
        # The marker outlives the token so a second submission is refused rather
        # than falling through to "unknown".
        won = await self._cache.add_if_absent(
            _SPENT_KEY.format(token_hash=token_hash),
            b"1",
            ttl_seconds=self._ttl,
        )
        if not won:
            logger.warning("password_reset.token_reused")
            return None

        await self._cache.delete(_TOKEN_KEY.format(token_hash=token_hash))
        return UUID(raw.decode())
