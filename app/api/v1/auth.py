"""Authentication endpoints.

Wiring only: every decision lives in :class:`~app.services.auth.AuthService`. The
router's own contribution is the HTTP shape — status codes, and the router-level
rate limit that covers every endpoint here including ones added later.

None of these routes names a business. A session proves identity; which salon the
caller is acting for is decided per request, in :mod:`app.api.v1.businesses`.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, status

from app.core.dependencies import (
    AuthServiceDep,
    CurrentUserDep,
    enforce_auth_ip_rate_limit,
)
from app.schemas.auth import (
    CurrentUserResponse,
    OtpRequest,
    OtpVerifyRequest,
    PasswordResetConfirmRequest,
    PasswordResetRequest,
    RefreshRequest,
    RegisterBusinessRequest,
    RegisteredBusinessResponse,
    SignOutRequest,
    StaffSignInRequest,
    TokenPairResponse,
)
from app.schemas.problem import problem_responses

router = APIRouter(
    prefix="/auth",
    tags=["auth"],
    # Applied to the whole router rather than per endpoint: an auth route added
    # later is rate limited because it is in this file, not because somebody
    # remembered to decorate it.
    dependencies=[Depends(enforce_auth_ip_rate_limit)],
)

_UNAUTHORIZED = problem_responses(status.HTTP_401_UNAUTHORIZED)
_RATE_LIMITED = problem_responses(status.HTTP_429_TOO_MANY_REQUESTS)


@router.post(
    "/staff/sign-in",
    summary="Sign in with an email and password",
    response_model=TokenPairResponse,
    responses=_UNAUTHORIZED | _RATE_LIMITED,
)
async def staff_sign_in(payload: StaffSignInRequest, auth: AuthServiceDep) -> TokenPairResponse:
    """Exchange a password for a session.

    Answers identically for an unknown address, a wrong password and a
    deactivated account.
    """
    session = await auth.sign_in_staff(email=payload.email, password=payload.password)
    return TokenPairResponse.from_session(session)


@router.post(
    "/otp/request",
    summary="Request a one-time sign-in code",
    status_code=status.HTTP_202_ACCEPTED,
    responses=_RATE_LIMITED,
)
async def request_otp(payload: OtpRequest, auth: AuthServiceDep) -> None:
    """Send a code by SMS.

    Answers 202 whether or not the number is known: an endpoint that said
    otherwise would be a way to test which numbers have booked here.
    """
    await auth.request_otp(phone_e164=payload.phone_e164)


@router.post(
    "/otp/verify",
    summary="Sign in with a one-time code",
    response_model=TokenPairResponse,
    responses=_UNAUTHORIZED,
)
async def verify_otp(payload: OtpVerifyRequest, auth: AuthServiceDep) -> TokenPairResponse:
    """Exchange a one-time code for a session, registering the caller if new."""
    session = await auth.verify_otp(
        phone_e164=payload.phone_e164,
        code=payload.code,
        full_name=payload.full_name,
    )
    return TokenPairResponse.from_session(session)


@router.post(
    "/refresh",
    summary="Rotate a refresh token",
    response_model=TokenPairResponse,
    responses=_UNAUTHORIZED,
)
async def refresh(payload: RefreshRequest, auth: AuthServiceDep) -> TokenPairResponse:
    """Exchange a refresh token for a new pair.

    The presented token is spent. Presenting it twice revokes the whole session
    family — see :class:`~app.services.sessions.SessionStore`.
    """
    session = await auth.refresh(refresh_token=payload.refresh_token)
    return TokenPairResponse.from_session(session)


@router.post(
    "/sign-out",
    summary="End one session",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def sign_out(payload: SignOutRequest, auth: AuthServiceDep) -> None:
    """Revoke one session.

    Deliberately 204 even for an unknown token: sign-out is not a place to learn
    whether a token was real.
    """
    await auth.sign_out(refresh_token=payload.refresh_token)


@router.post(
    "/sign-out-everywhere",
    summary="End every session on every device",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=_UNAUTHORIZED,
)
async def sign_out_everywhere(principal: CurrentUserDep, auth: AuthServiceDep) -> None:
    """Revoke all of the caller's sessions."""
    await auth.sign_out_everywhere(principal)


@router.post(
    "/register-business",
    summary="Onboard a salon and its first owner",
    status_code=status.HTTP_201_CREATED,
    response_model=RegisteredBusinessResponse,
    responses=problem_responses(status.HTTP_409_CONFLICT) | _RATE_LIMITED,
)
async def register_business(
    payload: RegisterBusinessRequest, auth: AuthServiceDep
) -> RegisteredBusinessResponse:
    """Create the user, the business and the owner membership in one transaction.

    The slug in the response may differ from the one requested: taken slugs are
    disambiguated server-side rather than rejected.
    """
    registered = await auth.register_business(
        business_name=payload.business_name,
        owner_name=payload.owner_name,
        email=payload.email,
        password=payload.password,
        phone_e164=payload.phone_e164,
        timezone=payload.timezone,
        requested_slug=payload.requested_slug,
    )
    return RegisteredBusinessResponse.of(registered)


@router.post(
    "/password-reset/request",
    summary="Email a password-reset link",
    status_code=status.HTTP_202_ACCEPTED,
    responses=_RATE_LIMITED,
)
async def request_password_reset(payload: PasswordResetRequest, auth: AuthServiceDep) -> None:
    """Send a single-use reset link.

    Answers 202 for an unknown address too, for the same reason the code endpoint
    does.
    """
    await auth.request_password_reset(email=payload.email)


@router.post(
    "/password-reset/confirm",
    summary="Set a new password with a reset token",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=_UNAUTHORIZED,
)
async def confirm_password_reset(
    payload: PasswordResetConfirmRequest, auth: AuthServiceDep
) -> None:
    """Spend the token and set the password. Every existing session is revoked."""
    await auth.reset_password(token=payload.token, new_password=payload.password)


@router.get(
    "/me",
    summary="Who am I",
    response_model=CurrentUserResponse,
    responses=_UNAUTHORIZED,
)
async def me(principal: CurrentUserDep) -> CurrentUserResponse:
    """Return the verified identity behind the access token.

    No role: the caller holds a different one at every business they are attached
    to, so there is no business-independent answer. Ask
    ``GET /businesses/{slug}/me`` for that.
    """
    return CurrentUserResponse(
        user_id=principal.user_id,
        is_platform_admin=principal.is_platform_admin,
    )
