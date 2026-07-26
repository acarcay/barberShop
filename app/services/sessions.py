"""Refresh-token sessions, stored in Redis.

A session is a *family* of refresh tokens: the one issued at sign-in, and every
token that has replaced it since. Exactly one member of a family is live at any
moment, so the family record holds just that one hash rather than the whole
chain.

**Why Redis and not PostgreSQL.** Refresh tokens are short-lived by nature,
write-heavy (one write per rotation, i.e. one per access-token lifetime per
signed-in user), and entirely governed by a TTL — which is the whole storage
policy, with no expiry column to sweep and no job to forget to schedule. The
cost of that choice is real and worth stating: flushing Redis signs everybody
out, and there is no queryable history behind a "your devices" screen. Both are
recoverable inconveniences; neither is a security failure.

**Reuse detection.** Rotation must be atomic or it is not rotation: two requests
presenting the same token concurrently could otherwise both read "not yet
rotated" and both be issued a successor, leaving two live sessions from one
secret. The atomicity comes from :meth:`CachePort.add_if_absent` — the *spend
marker*. Exactly one caller can create it; anyone else, whether concurrent or
days later, learns the token was already spent.

A spent token being presented again means the secret was used twice. A correct
client never does that, so it is treated as theft: the whole family is revoked,
which logs out the thief and the legitimate holder together. The holder signs in
again. The alternative leaves the thief a working session, which is strictly
worse.

The spend marker outlives the token it retires — it has to, or replay a minute
later would be indistinguishable from an unknown token and would go unpunished.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import StrEnum, auto
from typing import Final
from uuid import UUID, uuid4

from app.core.logging import get_logger
from app.core.security import generate_opaque_token, hash_opaque_token
from app.integrations.protocols import CachePort

logger = get_logger("app.sessions")

_TOKEN_KEY: Final = "session:token:{token_hash}"  # noqa: S105 - a key template
_SPENT_KEY: Final = "session:spent:{token_hash}"
_FAMILY_KEY: Final = "session:family:{family_id}"
_USER_KEY: Final = "session:user:{user_id}"

MAX_FAMILIES_PER_USER: Final = 50
"""How many concurrent sessions one user's "sign out everywhere" can reach.

Bounded because the list is stored as one value. Fifty devices is far past
plausible; the oldest entry is dropped past that, and the only consequence is
that a very old session has to expire on its own rather than being revoked
early.
"""


def _families_in(record: dict[str, object]) -> list[str]:
    """Read the family list out of a decoded user record.

    Defensive about the shape because the value came back through JSON: a record
    written by an older revision, or truncated, should cost this user their "sign
    out everywhere" reach rather than raising mid-revocation.
    """
    raw = record.get("families")
    if not isinstance(raw, list):
        return []
    return [str(value) for value in raw]


class RotationOutcome(StrEnum):
    """Why a rotation attempt ended the way it did."""

    ROTATED = auto()
    UNKNOWN = auto()
    """No such live token: never issued, already revoked, or expired."""

    REPLAYED = auto()
    """Presented a token that was already spent. The family has been revoked."""


@dataclass(frozen=True, slots=True)
class IssuedRefreshToken:
    """A newly minted refresh token. The plaintext exists only here and in the response."""

    token: str
    family_id: UUID
    user_id: UUID


@dataclass(frozen=True, slots=True)
class RotationResult:
    """The result of exchanging one refresh token for the next."""

    outcome: RotationOutcome
    issued: IssuedRefreshToken | None = None

    @property
    def ok(self) -> bool:
        """Whether a successor was issued."""
        return self.outcome is RotationOutcome.ROTATED and self.issued is not None


class SessionStore:
    """Issues, rotates and revokes refresh tokens."""

    def __init__(self, *, cache: CachePort, ttl_seconds: int) -> None:
        self._cache = cache
        self._ttl = ttl_seconds

    # --- issuing ----------------------------------------------------------
    async def start_session(self, user_id: UUID) -> IssuedRefreshToken:
        """Open a new session — a new family — for ``user_id``."""
        family_id = uuid4()
        issued = await self._mint(user_id=user_id, family_id=family_id)
        await self._remember_family(user_id=user_id, family_id=family_id)
        logger.info(
            "session.started",
            extra={"user_id": str(user_id), "family_id": str(family_id)},
        )
        return issued

    async def rotate(self, token: str) -> RotationResult:
        """Spend ``token`` and issue its successor.

        Every branch that is not a successful rotation leaves the caller with no
        usable session, and the replay branch takes the rest of the family down
        with it.
        """
        token_hash = hash_opaque_token(token)
        record = await self._read(_TOKEN_KEY.format(token_hash=token_hash))

        if record is None:
            # Nothing live under this hash. If it was ever spent, the marker
            # says so — and says which family to punish. Without this branch a
            # replayed token would be indistinguishable from a typo.
            return await self._handle_missing_token(token_hash)

        family_id = UUID(str(record["family_id"]))
        user_id = UUID(str(record["user_id"]))

        # The atomic step. Whoever creates the marker owns the rotation; anyone
        # else — including a request racing this one right now — is a replay.
        won = await self._cache.add_if_absent(
            _SPENT_KEY.format(token_hash=token_hash),
            str(family_id).encode(),
            ttl_seconds=self._ttl,
        )
        if not won:
            await self.revoke_family(family_id)
            self._log_replay(user_id=user_id, family_id=family_id, race=True)
            return RotationResult(RotationOutcome.REPLAYED)

        family = await self._read(_FAMILY_KEY.format(family_id=family_id))
        if family is None or str(family.get("current")) != token_hash:
            # The family was revoked, or has already moved on to a successor.
            # Either way this token is not the live one and must not mint.
            await self.revoke_family(family_id)
            return RotationResult(RotationOutcome.UNKNOWN)

        await self._cache.delete(_TOKEN_KEY.format(token_hash=token_hash))
        issued = await self._mint(user_id=user_id, family_id=family_id)
        return RotationResult(RotationOutcome.ROTATED, issued=issued)

    # --- revoking ---------------------------------------------------------
    async def revoke_token(self, token: str) -> bool:
        """End the session ``token`` belongs to. Reports whether anything was live.

        Signing out revokes the *family*, not just the token presented: leaving
        the family alive would mean a client that had already rotated could keep
        refreshing after the user asked to be signed out.
        """
        record = await self._read(_TOKEN_KEY.format(token_hash=hash_opaque_token(token)))
        if record is None:
            return False
        await self.revoke_family(UUID(str(record["family_id"])))
        return True

    async def revoke_family(self, family_id: UUID) -> None:
        """Revoke one session. Idempotent.

        The family record goes first: while it is absent, any rotation already in
        flight fails its ``current`` check and mints nothing. Deleting the live
        token first would leave a window where the family still looked valid.
        """
        family = await self._read(_FAMILY_KEY.format(family_id=family_id))
        await self._cache.delete(_FAMILY_KEY.format(family_id=family_id))
        if family is not None:
            current = str(family.get("current", ""))
            if current:
                await self._cache.delete(_TOKEN_KEY.format(token_hash=current))

    async def revoke_all_for(self, user_id: UUID) -> int:
        """Revoke every session this user holds. Returns how many were touched.

        Deliberately global rather than per business: the user is asking to be
        signed out, and they hold one identity across every salon they are
        attached to.
        """
        record = await self._read(_USER_KEY.format(user_id=user_id))
        if record is None:
            return 0

        families = [UUID(value) for value in _families_in(record)]
        for family_id in families:
            await self.revoke_family(family_id)
        await self._cache.delete(_USER_KEY.format(user_id=user_id))

        logger.info(
            "session.revoked_all",
            extra={"user_id": str(user_id), "families": len(families)},
        )
        return len(families)

    # --- internals --------------------------------------------------------
    async def _handle_missing_token(self, token_hash: str) -> RotationResult:
        spent = await self._cache.get(_SPENT_KEY.format(token_hash=token_hash))
        if spent is None:
            return RotationResult(RotationOutcome.UNKNOWN)

        family_id = UUID(spent.decode())
        await self.revoke_family(family_id)
        self._log_replay(user_id=None, family_id=family_id, race=False)
        return RotationResult(RotationOutcome.REPLAYED)

    async def _mint(self, *, user_id: UUID, family_id: UUID) -> IssuedRefreshToken:
        token = generate_opaque_token()
        token_hash = hash_opaque_token(token)

        await self._write(
            _TOKEN_KEY.format(token_hash=token_hash),
            {"user_id": str(user_id), "family_id": str(family_id)},
        )
        await self._write(
            _FAMILY_KEY.format(family_id=family_id),
            {"user_id": str(user_id), "current": token_hash},
        )
        return IssuedRefreshToken(token=token, family_id=family_id, user_id=user_id)

    async def _remember_family(self, *, user_id: UUID, family_id: UUID) -> None:
        key = _USER_KEY.format(user_id=user_id)
        record = await self._read(key)
        families = _families_in(record) if record is not None else []
        families.append(str(family_id))
        await self._write(key, {"families": families[-MAX_FAMILIES_PER_USER:]})

    async def _read(self, key: str) -> dict[str, object] | None:
        raw = await self._cache.get(key)
        if raw is None:
            return None
        parsed: dict[str, object] = json.loads(raw)
        return parsed

    async def _write(self, key: str, payload: dict[str, object]) -> None:
        await self._cache.set(key, json.dumps(payload).encode(), ttl_seconds=self._ttl)

    def _log_replay(self, *, user_id: UUID | None, family_id: UUID, race: bool) -> None:
        """Record the theft signal. Never the token itself."""
        logger.warning(
            "session.refresh_token_replayed",
            extra={
                "user_id": str(user_id) if user_id else None,
                "family_id": str(family_id),
                # A concurrent double-spend is more likely a buggy client
                # retrying than a thief; a cold replay of a token retired
                # minutes ago is the shape that should worry an operator.
                "concurrent": race,
            },
        )
