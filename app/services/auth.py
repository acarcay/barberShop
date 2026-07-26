"""Authentication: credentials in, sessions out.

Framework-agnostic. Raises :class:`~app.core.exceptions.AppError` subclasses; the
API layer turns them into problem documents.

**Two ways in, one session model.**

===========  ==================  ===================================
Actor        Credential          Endpoint
===========  ==================  ===================================
Staff        email + password    ``POST /auth/staff/sign-in``
Customer     phone + SMS code    ``POST /auth/otp/request`` → ``/verify``
===========  ==================  ===================================

Neither flow names a business, and that is the central design decision. A session
proves *who you are*; which salon you are acting for — and therefore what you may
do — is settled per request from the path, against ``business_members``. The
alternative, baking a business into the token, would mean a barber who cuts hair
at one salon and books at another needs two sessions to be one person, and would
make a demotion take effect only at the next sign-in.

**What every failure has in common.** Sign-in answers the same way for an unknown
address, a wrong password, and a deactivated account. Distinguishing them turns
the endpoint into an oracle for which addresses have accounts. The one deliberate
exception is business registration, which must say "that email is taken" to be
usable at all — every signup form in existence makes that trade.
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID, uuid4

from sqlalchemy.exc import IntegrityError

from app.core.config import Settings
from app.core.exceptions import ConflictError, UnauthorizedError
from app.core.logging import get_logger
from app.core.principal import Principal
from app.core.security import (
    create_access_token_for,
    hash_password,
    verify_password,
)
from app.integrations.notifications import EMAIL
from app.integrations.protocols import NotificationSenderPort
from app.models import Business
from app.models.business import DEFAULT_TIMEZONE
from app.repositories.business import (
    BusinessRepository,
    RegistrationRepository,
    SlugTakenError,
)
from app.repositories.identity import IdentityRepository
from app.services.otp import OtpService
from app.services.password_reset import PasswordResetTokens
from app.services.rate_limit import RateLimit, RateLimiter
from app.services.sessions import SessionStore
from app.services.slugs import (
    MAX_COLLISION_ATTEMPTS,
    numbered_variant,
    random_variant,
    slugify,
)

logger = get_logger("app.auth")

_INVALID_CREDENTIALS = "Those sign-in details are not correct."
_SESSION_INVALID = "That session is no longer valid."
_RESET_INVALID = "That reset link has expired or has already been used."

SIGN_IN_LIMIT = RateLimit(limit=5, window_seconds=900)
"""Five password attempts per address per fifteen minutes.

Password sign-in is the one endpoint where an attacker can test a guess against a
*low-entropy* secret, so it gets the tightest per-identifier limit in the system.
"""

RESET_REQUEST_LIMIT = RateLimit(limit=3, window_seconds=900)
"""Three reset emails per address per fifteen minutes — the mailbox owner is the
victim of a flood here, and they may not even be a user."""

_SIGN_IN_BUCKET = "staff_sign_in"
_RESET_BUCKET = "password_reset"


@dataclass(frozen=True, slots=True)
class IssuedSession:
    """What a successful sign-in hands back."""

    access_token: str
    refresh_token: str
    expires_in_seconds: int
    principal: Principal


@dataclass(frozen=True, slots=True)
class RegisteredBusiness:
    """The result of onboarding: a tenant, its owner, and a session for them."""

    business_id: UUID
    slug: str
    name: str
    session: IssuedSession


class AuthService:
    """Turns credentials into sessions, and refresh tokens into new ones."""

    def __init__(
        self,
        *,
        identities: IdentityRepository,
        businesses: BusinessRepository,
        registrations: RegistrationRepository,
        sessions: SessionStore,
        otp: OtpService,
        resets: PasswordResetTokens,
        limiter: RateLimiter,
        notifications: NotificationSenderPort,
        settings: Settings,
    ) -> None:
        self._identities = identities
        self._businesses = businesses
        self._registrations = registrations
        self._sessions = sessions
        self._otp = otp
        self._resets = resets
        self._limiter = limiter
        self._notifications = notifications
        self._settings = settings

    # --- staff ------------------------------------------------------------
    async def sign_in_staff(self, *, email: str, password: str) -> IssuedSession:
        """Verify a password and open a session.

        Raises:
            RateLimitedError: once this address has spent its attempt allowance.
            UnauthorizedError: for every other failure — unknown address, wrong
                password, deactivated account, or an account with no password set.
        """
        await self._limiter.hit(bucket=_SIGN_IN_BUCKET, identity=email, policy=SIGN_IN_LIMIT)

        user = await self._identities.get_by_email(email)
        # Verified even when there is no user, so a missing account and a wrong
        # password take the same time. verify_password handles the None hash.
        password_ok = verify_password(password, user.hashed_password if user else None)

        if user is None or not password_ok:
            logger.warning(
                "auth.sign_in_refused",
                extra={"refusal": "credentials", "known_account": user is not None},
            )
            raise UnauthorizedError(_INVALID_CREDENTIALS)

        if not user.is_active:
            logger.warning("auth.sign_in_refused", extra={"refusal": "inactive"})
            raise UnauthorizedError(_INVALID_CREDENTIALS)

        # Proving the password clears the failed-attempt history: the limit exists
        # to bound guessing, and this caller has demonstrated they were not.
        await self._limiter.reset(bucket=_SIGN_IN_BUCKET, identity=email)
        return await self._open_session(user_id=user.id, is_platform_admin=user.is_platform_admin)

    # --- customer ---------------------------------------------------------
    async def request_otp(self, *, phone_e164: str) -> None:
        """Send a one-time code.

        Succeeds whether or not the number has an account: the endpoint must not
        reveal which numbers are known. Limits live in
        :class:`~app.services.otp.OtpService`.
        """
        await self._otp.request(phone_e164=phone_e164, sender_name=self._settings.PROJECT_NAME)

    async def verify_otp(
        self, *, phone_e164: str, code: str, full_name: str | None = None
    ) -> IssuedSession:
        """Verify a one-time code and open a session.

        Creates the platform identity on first successful verification — holding
        the number is the whole of what a customer account requires, and asking
        someone to register before they can prove it is a step with no purpose.

        Note the per-business ``customers`` record is *not* created here. Which
        salon this person is a customer of is not something a code can answer;
        that row appears when they first interact with a business.
        """
        await self._otp.verify(phone_e164=phone_e164, code=code)

        user = await self._identities.get_by_phone(phone_e164)
        if user is None:
            user = await self._identities.create(
                # Falling back to the number keeps full_name non-null without
                # inventing a name; staff see something they can act on.
                full_name=full_name or phone_e164,
                phone_e164=phone_e164,
            )
            logger.info("auth.customer_registered", extra={"user_id": str(user.id)})
        elif not user.is_active:
            # Reached only *after* a correct code, so this is not an oracle.
            raise UnauthorizedError(_INVALID_CREDENTIALS)

        return await self._open_session(user_id=user.id, is_platform_admin=user.is_platform_admin)

    # --- sessions ---------------------------------------------------------
    async def refresh(self, *, refresh_token: str) -> IssuedSession:
        """Exchange a refresh token for a new pair, rotating the old one.

        Replay handling lives in :class:`~app.services.sessions.SessionStore`;
        this method's job is to notice that the identity behind a rotated session
        may have been deactivated since it was issued.
        """
        result = await self._sessions.rotate(refresh_token)
        if result.issued is None:
            # Replay and "unknown token" answer identically. The store has
            # already revoked the family in the replay case, and that revocation
            # needs no special handling to survive the 401 that follows: session
            # state lives in Redis, outside the database transaction this request
            # is about to roll back.
            logger.info("auth.refresh_refused", extra={"outcome": result.outcome.value})
            raise UnauthorizedError(_SESSION_INVALID)

        issued = result.issued
        user = await self._identities.get(issued.user_id)
        if user is None or not user.is_active:
            # Deactivated between sign-in and refresh. Refresh is exactly the
            # checkpoint where that should take effect.
            await self._sessions.revoke_family(issued.family_id)
            raise UnauthorizedError(_SESSION_INVALID)

        principal = Principal(
            user_id=user.id,
            token_id=str(uuid4()),
            is_platform_admin=user.is_platform_admin,
        )
        return IssuedSession(
            access_token=create_access_token_for(principal, settings=self._settings),
            refresh_token=issued.token,
            expires_in_seconds=self._settings.ACCESS_TOKEN_TTL_SECONDS,
            principal=principal,
        )

    async def sign_out(self, *, refresh_token: str) -> None:
        """End the session a refresh token belongs to. Silent for an unknown token."""
        revoked = await self._sessions.revoke_token(refresh_token)
        if revoked:
            logger.info("auth.signed_out")

    async def sign_out_everywhere(self, principal: Principal) -> int:
        """Revoke every session this user holds, on every device."""
        return await self._sessions.revoke_all_for(principal.user_id)

    # --- onboarding -------------------------------------------------------
    async def register_business(
        self,
        *,
        business_name: str,
        owner_name: str,
        email: str,
        password: str,
        phone_e164: str | None = None,
        timezone: str | None = None,
        requested_slug: str | None = None,
    ) -> RegisteredBusiness:
        """Create a user, a business and an owner membership in one transaction.

        All three or none. A user with no business cannot sign in anywhere useful
        and would block the address on a retry; a business with no owner is
        unreachable and invisible to every endpoint that requires a membership.
        The caller's unit of work spans the whole thing, so a failure at any point
        rolls the rest back.

        Raises:
            ConflictError: if the email already has an account. Deliberately
                distinguishable, unlike sign-in: a signup form that cannot say
                "you already have an account" is unusable.
        """
        if await self._identities.get_by_email(email) is not None:
            raise ConflictError("An account already exists for that email address.")

        try:
            user = await self._identities.create(
                full_name=owner_name,
                email=email,
                phone_e164=phone_e164,
                hashed_password=hash_password(password),
            )
        except IntegrityError as exc:
            # Lost the race against a concurrent registration, or the phone
            # number belongs to an existing customer account.
            raise ConflictError("Those details are already registered.") from exc

        business = await self._claim_business(
            name=business_name,
            timezone=timezone or DEFAULT_TIMEZONE,
            requested_slug=requested_slug,
        )
        await self._registrations.add_owner(business, user_id=user.id)

        logger.info(
            "business.registered",
            extra={"business_id": str(business.id), "slug": business.slug},
        )
        session = await self._open_session(
            user_id=user.id, is_platform_admin=user.is_platform_admin
        )
        return RegisteredBusiness(
            business_id=business.id,
            slug=business.slug,
            name=business.name,
            session=session,
        )

    # --- password reset ---------------------------------------------------
    async def request_password_reset(self, *, email: str) -> None:
        """Email a single-use reset link. Silent about whether the address exists.

        Returns normally for an unknown address and for an account that has no
        password (a customer who only ever used SMS codes): both would otherwise
        be distinguishable from a real staff account, which makes this endpoint an
        account-enumeration oracle aimed at the whole user table.
        """
        await self._limiter.hit(bucket=_RESET_BUCKET, identity=email, policy=RESET_REQUEST_LIMIT)

        user = await self._identities.get_by_email(email)
        if user is None or not user.is_active or user.hashed_password is None:
            logger.info("password_reset.ignored", extra={"known_account": user is not None})
            return

        reset = await self._resets.issue(user.id)
        await self._notifications.send(
            channel=EMAIL,
            recipient=email,
            subject=f"{self._settings.PROJECT_NAME} — şifre sıfırlama",
            body=(
                f"{self._settings.PASSWORD_RESET_URL}?token={reset.token}\n\n"
                f"Bu bağlantı {self._resets.ttl_seconds // 60} dakika geçerlidir "
                "ve yalnızca bir kez kullanılabilir."
            ),
        )

    async def reset_password(self, *, token: str, new_password: str) -> None:
        """Spend a reset token and set a new password.

        Every session is revoked afterwards. A reset is what someone does when
        they believe their account is compromised, so leaving the sessions that
        were open at the time alive would defeat the point of resetting.

        Raises:
            UnauthorizedError: if the token is unknown, expired or already spent.
        """
        user_id = await self._resets.consume(token)
        if user_id is None:
            raise UnauthorizedError(_RESET_INVALID)

        user = await self._identities.get(user_id)
        if user is None or not user.is_active:
            raise UnauthorizedError(_RESET_INVALID)

        await self._identities.set_password(user, hashed_password=hash_password(new_password))
        revoked = await self._sessions.revoke_all_for(user.id)
        logger.info(
            "password_reset.completed",
            extra={"user_id": str(user.id), "sessions_revoked": revoked},
        )

    # --- internals --------------------------------------------------------
    async def _open_session(self, *, user_id: UUID, is_platform_admin: bool) -> IssuedSession:
        issued = await self._sessions.start_session(user_id)
        principal = Principal(
            user_id=user_id,
            token_id=str(uuid4()),
            is_platform_admin=is_platform_admin,
        )
        logger.info("auth.session_issued", extra={"user_id": str(user_id)})
        return IssuedSession(
            access_token=create_access_token_for(principal, settings=self._settings),
            refresh_token=issued.token,
            expires_in_seconds=self._settings.ACCESS_TOKEN_TTL_SECONDS,
            principal=principal,
        )

    async def _claim_business(
        self, *, name: str, timezone: str, requested_slug: str | None
    ) -> Business:
        """Insert the business under the first slug that is actually free.

        Two layers, because a pre-check alone cannot be correct: ``slug_taken``
        skips the obvious collisions cheaply, and the ``IntegrityError`` from the
        unique constraint settles the race that the check cannot see. Only the
        second one is authoritative.
        """
        base = slugify(requested_slug or name)

        for attempt in range(1, MAX_COLLISION_ATTEMPTS + 1):
            candidate = base if attempt == 1 else numbered_variant(base, attempt)
            if await self._businesses.slug_taken(candidate):
                continue
            try:
                return await self._registrations.claim_slug(
                    Business(slug=candidate, name=name, timezone=timezone, is_active=True)
                )
            except SlugTakenError:
                continue

        # Contended past the numbered range, or unlucky enough to lose several
        # races. A random suffix does not need to know what already exists.
        for _ in range(3):
            try:
                return await self._registrations.claim_slug(
                    Business(
                        slug=random_variant(base), name=name, timezone=timezone, is_active=True
                    )
                )
            except SlugTakenError:
                continue

        raise ConflictError("Could not allocate a unique address for that name.")
