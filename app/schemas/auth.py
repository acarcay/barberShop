"""Authentication wire contract.

Normalisation happens here, at the edge, and nowhere else. Email is lower-cased
so that ``Ada@Example.com`` and ``ada@example.com`` cannot become two accounts
that both believe they own the address, and phone numbers are required in E.164 so
that ``+90 532 111 22 33`` and ``+905321112233`` are the same person. Both are
identity keys, and an identity key that has two spellings is not one.
"""

from __future__ import annotations

from typing import Self
from uuid import UUID

from pydantic import EmailStr, Field, field_validator

from app.models.enums import ActingRole
from app.schemas.base import Schema
from app.services.auth import IssuedSession, RegisteredBusiness

PHONE_PATTERN = r"^\+[1-9]\d{7,14}$"
"""E.164: a leading +, no spaces, no separators."""

MIN_PASSWORD_LENGTH = 12
"""Long rather than complex.

Composition rules ("one symbol, one digit") push people towards ``Password1!``,
which is short and guessable. Length is the property that actually costs an
attacker anything, and Argon2id does not care how long the input is.
"""


class _Password(Schema):
    """Shared password field. No maximum: a limit here is a limit on passphrases."""

    password: str = Field(min_length=MIN_PASSWORD_LENGTH)


class StaffSignInRequest(Schema):
    """Password sign-in. No business — the session is not scoped to one."""

    email: EmailStr
    # Deliberately no min_length: the rule belongs on the *setting* of a
    # password, not on the checking of one. Rejecting a short attempt as a 422
    # would tell an attacker their guess was too short to be this user's password.
    password: str = Field(min_length=1)

    @field_validator("email")
    @classmethod
    def _normalise(cls, value: str) -> str:
        return value.strip().lower()


class OtpRequest(Schema):
    """Ask for a one-time code."""

    phone_e164: str = Field(pattern=PHONE_PATTERN, max_length=16)


class OtpVerifyRequest(Schema):
    """Exchange a one-time code for a session."""

    phone_e164: str = Field(pattern=PHONE_PATTERN, max_length=16)
    code: str = Field(min_length=4, max_length=10)
    # Offered on first sign-in; ignored once the person is known.
    full_name: str | None = Field(default=None, max_length=200)


class RefreshRequest(Schema):
    """Exchange a refresh token for a new pair."""

    refresh_token: str = Field(min_length=1, max_length=512)


class SignOutRequest(Schema):
    """End one session."""

    refresh_token: str = Field(min_length=1, max_length=512)


class RegisterBusinessRequest(_Password):
    """Onboard a salon and its first owner in one call."""

    business_name: str = Field(min_length=2, max_length=200)
    owner_name: str = Field(min_length=2, max_length=200)
    email: EmailStr
    phone_e164: str | None = Field(default=None, pattern=PHONE_PATTERN, max_length=16)
    timezone: str | None = Field(default=None, max_length=64)
    # A hint, not a reservation. Taken slugs are disambiguated server-side, so the
    # slug that comes back may not be the one that went in.
    requested_slug: str | None = Field(default=None, min_length=2, max_length=63)

    @field_validator("email")
    @classmethod
    def _normalise(cls, value: str) -> str:
        return value.strip().lower()


class PasswordResetRequest(Schema):
    """Ask for a reset link."""

    email: EmailStr

    @field_validator("email")
    @classmethod
    def _normalise(cls, value: str) -> str:
        return value.strip().lower()


class PasswordResetConfirmRequest(_Password):
    """Spend a reset token and set a new password."""

    token: str = Field(min_length=1, max_length=512)


class TokenPairResponse(Schema):
    """A newly issued session.

    The refresh token appears here and nowhere else — it is never returned by any
    other endpoint and never logged.
    """

    access_token: str
    refresh_token: str
    token_type: str = "Bearer"  # noqa: S105 - the RFC 6750 scheme name
    expires_in: int = Field(description="Access token lifetime in seconds.")

    @classmethod
    def from_session(cls, session: IssuedSession) -> Self:
        """Map the service result onto the wire format."""
        return cls(
            access_token=session.access_token,
            refresh_token=session.refresh_token,
            token_type="Bearer",  # noqa: S106 - the scheme, not a secret
            expires_in=session.expires_in_seconds,
        )


class RegisteredBusinessResponse(Schema):
    """What onboarding hands back, including a session for the new owner."""

    business_id: UUID
    slug: str
    name: str
    tokens: TokenPairResponse

    @classmethod
    def of(cls, registered: RegisteredBusiness) -> Self:
        """Map the service result onto the wire format."""
        return cls(
            business_id=registered.business_id,
            slug=registered.slug,
            name=registered.name,
            tokens=TokenPairResponse.from_session(registered.session),
        )


class CurrentUserResponse(Schema):
    """Who the caller is, independent of any business."""

    user_id: UUID
    is_platform_admin: bool


class CurrentActorResponse(Schema):
    """Who the caller is *at one business*, and what role that gives them."""

    user_id: UUID
    business_id: UUID
    role: ActingRole
    member_id: UUID | None = None
    customer_id: UUID | None = None
