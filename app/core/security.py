"""Password hashing, access tokens and opaque secrets.

Framework-agnostic on purpose: nothing here imports FastAPI, so services and
workers can use it too. Argon2id for passwords (via ``pwdlib``), HS256 JWTs for
access tokens, and opaque high-entropy strings for everything that must be
revocable.

**What the access token carries, and what it deliberately does not.** It carries
the user id, a token id, and the platform-admin flag. It does *not* carry a
business or a role: those are resolved per request from ``business_members``,
because one session serves a user who may be an owner at one salon and a
customer at another. The trade is explicit — a per-request membership lookup in
exchange for authorisation that reflects the database rather than whatever was
true at sign-in.

The platform-admin flag is the one exception, signed into the token so that
support access is auditable against a specific session rather than re-read (and
therefore re-grantable mid-session) on every call.

**Why refresh tokens are not JWTs.** A JWT is valid until it expires, which is
precisely what a refresh token must not be: firing a staff member has to cut
access immediately. Refresh tokens are therefore random secrets whose SHA-256
hash is stored, so every use is a lookup that revocation can fail. SHA-256
rather than Argon2 because the token already carries 256 bits of entropy —
there is no low-entropy secret to slow an attacker down over, and refresh
happens often enough that a deliberate KDF would be felt.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from uuid import UUID, uuid4

import jwt
from pwdlib import PasswordHash

from app.core.config import Settings
from app.core.exceptions import UnauthorizedError
from app.core.principal import Principal

_password_hash: Final = PasswordHash.recommended()
"""Argon2id with pwdlib's recommended parameters."""

TOKEN_TYPE_ACCESS: Final = "access"  # noqa: S105 - a claim value, not a credential

OPAQUE_TOKEN_BYTES: Final = 32
"""256 bits. Enough that guessing is not a threat model."""

_DUMMY_HASH: Final = _password_hash.hash("timing-attack-placeholder")
"""Verified against when no user matches, so login costs the same either way."""


@dataclass(frozen=True, slots=True)
class TokenPayload:
    """Decoded and verified access token."""

    subject: str
    token_id: str
    issued_at: datetime
    expires_at: datetime
    is_platform_admin: bool = False

    def to_principal(self) -> Principal:
        """Rebuild the verified identity this token stands for.

        Raises:
            UnauthorizedError: if the subject is not a user id. A well-formed
                signature over the wrong shape is still not an identity.
        """
        try:
            user_id = UUID(self.subject)
        except ValueError as exc:
            raise UnauthorizedError("The access token subject is not a user id.") from exc

        return Principal(
            user_id=user_id,
            token_id=self.token_id,
            is_platform_admin=self.is_platform_admin,
        )


def hash_password(password: str) -> str:
    """Return an Argon2id hash of ``password``."""
    return _password_hash.hash(password)


def verify_password(password: str, password_hash: str | None) -> bool:
    """Check ``password`` against ``password_hash``.

    A ``None`` hash still costs a full verification against a dummy. Returning
    early would make "no such user" and "no password set" measurably faster
    than a wrong password, which is an account-enumeration oracle.
    """
    if password_hash is None:
        _password_hash.verify(password, _DUMMY_HASH)
        return False
    return _password_hash.verify(password, password_hash)


def create_access_token(
    subject: str,
    *,
    settings: Settings,
    is_platform_admin: bool = False,
    expires_in: timedelta | None = None,
    claims: dict[str, Any] | None = None,
    token_id: str | None = None,
) -> str:
    """Mint a signed access token for ``subject``."""
    now = datetime.now(tz=UTC)
    expires_at = now + (expires_in or timedelta(seconds=settings.ACCESS_TOKEN_TTL_SECONDS))
    payload: dict[str, Any] = {
        **(claims or {}),
        "sub": subject,
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
        "jti": token_id or str(uuid4()),
        "typ": TOKEN_TYPE_ACCESS,
    }
    if is_platform_admin:
        # Omitted rather than set false, so the common token stays small and a
        # missing claim can only ever mean "not an admin".
        payload["adm"] = True

    return jwt.encode(
        payload,
        settings.SECRET_KEY.get_secret_value(),
        algorithm=settings.JWT_ALGORITHM,
    )


def create_access_token_for(principal: Principal, *, settings: Settings) -> str:
    """Mint an access token carrying every claim ``principal`` was built from."""
    return create_access_token(
        str(principal.user_id),
        settings=settings,
        is_platform_admin=principal.is_platform_admin,
        token_id=principal.token_id,
    )


def decode_access_token(token: str, *, settings: Settings) -> TokenPayload:
    """Verify ``token`` and return its payload.

    Raises:
        UnauthorizedError: if the token is expired, malformed or badly signed.
    """
    try:
        raw: dict[str, Any] = jwt.decode(
            token,
            settings.SECRET_KEY.get_secret_value(),
            algorithms=[settings.JWT_ALGORITHM],
            options={"require": ["exp", "iat", "sub"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise UnauthorizedError("The access token has expired.") from exc
    except jwt.InvalidTokenError as exc:
        raise UnauthorizedError("The access token is invalid.") from exc

    if raw.get("typ") != TOKEN_TYPE_ACCESS:
        raise UnauthorizedError("Unexpected token type.")

    return TokenPayload(
        subject=str(raw["sub"]),
        token_id=str(raw.get("jti", "")),
        issued_at=datetime.fromtimestamp(int(raw["iat"]), tz=UTC),
        expires_at=datetime.fromtimestamp(int(raw["exp"]), tz=UTC),
        is_platform_admin=raw.get("adm") is True,
    )


def generate_opaque_token() -> str:
    """Return a fresh high-entropy secret, URL-safe.

    Used for refresh tokens and password-reset tokens alike: both are secrets
    the server stores only as a hash, and both travel in places (a URL, a JSON
    body) where base64url is the safe alphabet.
    """
    return secrets.token_urlsafe(OPAQUE_TOKEN_BYTES)


def hash_opaque_token(token: str) -> str:
    """Hash an opaque token for storage.

    The store holds only this, so a Redis dump cannot be replayed against the
    API. Not salted, deliberately: the lookup is *by* the hash, and 256 bits of
    input entropy leaves nothing for a rainbow table to precompute.
    """
    return hashlib.sha256(token.encode()).hexdigest()


def tokens_match(presented_hash: str, stored_hash: str) -> bool:
    """Compare two token hashes without leaking their prefix through timing."""
    return hmac.compare_digest(presented_hash, stored_hash)
