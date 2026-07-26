"""One-time codes for customer sign-in.

Codes live in Redis rather than PostgreSQL. They are short-lived by nature, and
a TTL is the whole storage policy — no expiry column to query, no sweep job to
forget to schedule. What is worth auditing is the *sending*, which belongs in
``notification_log``, not the secret itself.

Only a hash of the code is stored, for the same reason passwords are hashed: a
Redis dump should not be a list of ways into customer accounts. Six digits is
low entropy, so the hash is not the defence here — the attempt cap is. The hash
exists so that a dump is not *immediately* a live credential.

**A code is not scoped to a business.** Proving you hold a phone number proves
who you are, and nothing about which salon you are booking at; scoping the code
would mean a customer with appointments at two shops needs two codes to sign in
once. Which business a request acts for is settled per request, from the path.

Three limits, each closing a different hole:

``request_policy``
    Three codes per number per fifteen minutes. Otherwise the endpoint is a free
    SMS cannon pointed at any number an attacker chooses — the victim is the
    number's owner, who never visited the site.
``max_attempts``
    A six-digit code is one in a million, which is plenty *only* if guessing is
    capped. Five wrong tries burns the code.
``ttl``
    A code that outlives the sign-in it was sent for is just a weaker password.
    The absolute expiry is stored *inside* the payload, so rewriting the entry
    after a wrong guess cannot extend the code's life — otherwise guessing would
    buy an attacker more time to guess.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from dataclasses import dataclass
from typing import Final

from app.core.exceptions import UnauthorizedError
from app.core.logging import get_logger
from app.integrations.notifications import SMS
from app.integrations.protocols import CachePort, NotificationSenderPort
from app.services.rate_limit import RateLimit, RateLimiter

logger = get_logger("app.otp")

_CODE_KEY: Final = "otp:code:{phone}"
_REQUEST_BUCKET: Final = "otp_request"

_BAD_CODE = "That code is not correct."
_NO_CODE = "That code has expired or was never issued."
_BURNED = "That code is no longer valid. Request a new one."


def _hash_code(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class OtpPolicy:
    """How strict the one-time code flow is."""

    ttl_seconds: int = 300
    length: int = 6
    max_attempts: int = 5
    max_requests: int = 3
    request_window_seconds: int = 900

    @property
    def request_policy(self) -> RateLimit:
        """The per-number send allowance."""
        return RateLimit(limit=self.max_requests, window_seconds=self.request_window_seconds)


class OtpService:
    """Issues and checks one-time codes."""

    def __init__(
        self,
        *,
        cache: CachePort,
        notifications: NotificationSenderPort,
        limiter: RateLimiter,
        policy: OtpPolicy | None = None,
    ) -> None:
        self._cache = cache
        self._notifications = notifications
        self._limiter = limiter
        self._policy = policy or OtpPolicy()

    async def request(self, *, phone_e164: str, sender_name: str) -> None:
        """Generate a code, store its hash and send it.

        Issuing a second code before the first expires *replaces* it: the newest
        code is the only live one. Otherwise every request would widen the set of
        valid secrets, and the attempt cap would apply per code rather than per
        number.

        Raises:
            RateLimitedError: once this number has been sent its allowance.
        """
        await self._limiter.hit(
            bucket=_REQUEST_BUCKET,
            identity=phone_e164,
            policy=self._policy.request_policy,
        )

        code = self._generate_code()
        expires_at = int(time.time()) + self._policy.ttl_seconds
        payload = json.dumps({"hash": _hash_code(code), "attempts": 0, "expires_at": expires_at})
        await self._cache.set(
            _CODE_KEY.format(phone=phone_e164),
            payload.encode(),
            ttl_seconds=self._policy.ttl_seconds,
        )

        await self._notifications.send(
            channel=SMS,
            recipient=phone_e164,
            body=f"{sender_name} giriş kodunuz: {code}",
        )
        # The code itself is never logged: this line exists to show that a send
        # happened, not what was sent.
        logger.info("otp.sent", extra={"ttl_seconds": self._policy.ttl_seconds})

    async def verify(self, *, phone_e164: str, code: str) -> None:
        """Check ``code`` and consume it.

        Raises:
            UnauthorizedError: if there is no live code, or it does not match.
        """
        key = _CODE_KEY.format(phone=phone_e164)
        raw = await self._cache.get(key)
        if raw is None:
            raise UnauthorizedError(_NO_CODE)

        state = json.loads(raw)
        attempts = int(state["attempts"]) + 1

        # compare_digest over the hashes, not the codes: equal-length inputs, and
        # no early exit on the first differing digit.
        if secrets.compare_digest(str(state["hash"]), _hash_code(code)):
            # Single use: a correct code is spent whether or not the session that
            # follows succeeds.
            await self._cache.delete(key)
            logger.info("otp.verified", extra={"attempts": attempts})
            return

        if attempts >= self._policy.max_attempts:
            await self._cache.delete(key)
            logger.warning("otp.attempts_exhausted", extra={"attempts": attempts})
            raise UnauthorizedError(_BURNED)

        # Rewrite with the incremented counter, carrying the *original* deadline.
        # Re-setting the entry must not push the expiry out.
        remaining = int(state["expires_at"]) - int(time.time())
        if remaining <= 0:
            await self._cache.delete(key)
            raise UnauthorizedError(_NO_CODE)

        state["attempts"] = attempts
        await self._cache.set(key, json.dumps(state).encode(), ttl_seconds=remaining)
        raise UnauthorizedError(_BAD_CODE)

    def _generate_code(self) -> str:
        upper_bound = 10**self._policy.length
        return str(secrets.randbelow(upper_bound)).zfill(self._policy.length)
