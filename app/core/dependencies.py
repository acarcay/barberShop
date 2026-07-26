"""FastAPI dependency wiring — the composition root.

This is the one module allowed to know about every layer at once: it reaches into
``app.state`` for the shared engine and clients, builds repositories, and injects
them into services. Routers depend on the aliases exported here and never
construct a repository themselves.

Authorisation composes as a chain, and the order is load-bearing::

    current_user          who is calling            (signed token)
        ↓
    current_business      which salon               (path slug or id, 404 if gone)
        ↓
    business_actor        bind RLS, then resolve the role from business_members
        ↓
    require_business_role is that role enough?      (403 or 404 — see below)

**Why binding RLS before the permission check is safe.** ``business_actor`` sets
``app.current_business_id`` from a *path* parameter, which looks like exactly the
thing :doc:`CLAUDE.md` forbids. The binding is not the authorisation: it only
scopes the transaction, and it has to happen first because the membership row that
decides the question is itself behind the policy. What matters is that no handler
body ever runs on a tenant the caller failed to qualify for — the refusal happens
inside the dependency chain, before the endpoint is entered.

**403 versus 404.** A caller who is *outside* a business gets 404: telling them
"forbidden" would confirm that the salon, and the resource they named inside it,
exists. A caller who is *inside* it but under-privileged gets 403, because
pretending their own workplace does not exist is unhelpful noise. The line is
membership, not role rank.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from typing import Annotated, cast
from uuid import UUID

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.database import Database
from app.core.exceptions import BadRequestError, ForbiddenError, NotFoundError, UnauthorizedError
from app.core.logging import get_logger
from app.core.principal import ActingRole, BusinessActor, Principal
from app.core.security import decode_access_token
from app.core.tenancy import TENANT_STATE_KEY, set_tenant_context
from app.integrations.notifications import build_notification_sender
from app.integrations.protocols import CachePort, NotificationSenderPort
from app.models import Business
from app.repositories.business import (
    BusinessRepository,
    CustomerRepository,
    MembershipRepository,
    RegistrationRepository,
)
from app.repositories.health import HealthRepository
from app.repositories.identity import IdentityRepository
from app.services.auth import AuthService
from app.services.authorization import RoleResolver
from app.services.health import HealthService
from app.services.members import MemberService
from app.services.otp import OtpPolicy, OtpService
from app.services.password_reset import PasswordResetTokens
from app.services.rate_limit import RateLimit, RateLimiter
from app.services.sessions import SessionStore

logger = get_logger("app.dependencies")

BUSINESS_SLUG_PARAM = "business_slug"
BUSINESS_ID_PARAM = "business_id"
MEMBER_ID_PARAM = "member_id"

_NO_SUCH_BUSINESS = "No such business."
"""Used for a missing slug, a deactivated salon, and a caller with no business
here. One message, because the three must not be distinguishable."""


def get_app_settings() -> Settings:
    """Injectable form of the settings singleton."""
    return get_settings()


def get_database(request: Request) -> Database:
    """Return the process-wide :class:`Database` created during start-up."""
    database = getattr(request.app.state, "database", None)
    if database is None:  # pragma: no cover - only reachable if lifespan was skipped
        msg = "Database is unavailable: the application lifespan did not run."
        raise RuntimeError(msg)
    return cast(Database, database)


def get_cache(request: Request) -> CachePort:
    """Return the process-wide cache client created during start-up."""
    cache = getattr(request.app.state, "cache", None)
    if cache is None:  # pragma: no cover - only reachable if lifespan was skipped
        msg = "Cache is unavailable: the application lifespan did not run."
        raise RuntimeError(msg)
    return cast(CachePort, cache)


async def get_db(request: Request) -> AsyncIterator[AsyncSession]:
    """Yield a request-scoped session.

    Commits when the handler returns normally, rolls back if it raises, and always
    closes — see :meth:`app.core.database.Database.session`.
    """
    async with get_database(request).session() as session:
        yield session


SettingsDep = Annotated[Settings, Depends(get_app_settings)]
SessionDep = Annotated[AsyncSession, Depends(get_db)]
CacheDep = Annotated[CachePort, Depends(get_cache)]


# --- identity ---------------------------------------------------------------
_bearer = HTTPBearer(auto_error=False, description="Access token from /auth/*")


async def current_user(
    settings: SettingsDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)] = None,
) -> Principal:
    """Verify the bearer token and return who is calling.

    Identity only. The token carries no business and no role, so nothing this
    returns authorises anything — see :mod:`app.core.principal`.
    """
    if credentials is None or not credentials.credentials:
        raise UnauthorizedError("This endpoint requires an access token.")

    return decode_access_token(credentials.credentials, settings=settings).to_principal()


CurrentUserDep = Annotated[Principal, Depends(current_user)]


# --- business ---------------------------------------------------------------
def _business_key(request: Request) -> tuple[str, str]:
    """Pull the business identifier out of the path.

    A slug wins when a route somehow carries both. Routes are expected to declare
    one or the other; a route with neither is a wiring mistake and says so rather
    than defaulting to something.
    """
    slug = request.path_params.get(BUSINESS_SLUG_PARAM)
    if slug is not None:
        return BUSINESS_SLUG_PARAM, str(slug)

    identifier = request.path_params.get(BUSINESS_ID_PARAM)
    if identifier is not None:
        return BUSINESS_ID_PARAM, str(identifier)

    msg = (
        f"This route takes a business dependency but declares neither "
        f"{{{BUSINESS_SLUG_PARAM}}} nor {{{BUSINESS_ID_PARAM}}} in its path."
    )
    raise RuntimeError(msg)


async def current_business(request: Request, session: SessionDep) -> Business:
    """Resolve the business this request addresses, from the path.

    Uses the *unbound* session: ``businesses`` carries no RLS policy precisely so
    that this lookup works before any tenant context exists, which is what the
    public booking page needs.

    Raises:
        NotFoundError: if no such business, or it is deactivated. A deactivated
            salon is a 404 rather than a 403 — it has no public existence, and
            saying "this exists but is switched off" leaks a customer list's worth
            of information about who has closed down.
    """
    kind, value = _business_key(request)
    businesses = BusinessRepository(session)

    if kind == BUSINESS_SLUG_PARAM:
        business = await businesses.get_by_slug(value)
    else:
        try:
            business = await businesses.get(UUID(value))
        except ValueError as exc:
            raise BadRequestError("That is not a valid business id.") from exc

    if business is None or not business.is_active:
        raise NotFoundError(_NO_SUCH_BUSINESS)
    return business


CurrentBusinessDep = Annotated[Business, Depends(current_business)]


async def business_actor(
    request: Request,
    principal: CurrentUserDep,
    business: CurrentBusinessDep,
    session: SessionDep,
) -> BusinessActor:
    """Bind the tenant for the rest of the transaction, then resolve the role.

    The binding is transaction-local (``set_config(..., is_local => true)``), so it
    dies with the unit of work and cannot ride a pooled connection into the next
    request. It happens here, once, rather than in each handler — a handler that
    forgot would read an empty database, which is safe but looks like a bug.
    """
    await set_tenant_context(session, business.id)
    # Published for anything reading the request outside the dependency graph —
    # log enrichment, middleware — and so there is a single source for it.
    setattr(request.state, TENANT_STATE_KEY, business.id)

    resolver = RoleResolver(
        memberships=MembershipRepository(session, business.id),
        customers=CustomerRepository(session, business.id),
        business_id=business.id,
    )
    return await resolver.resolve(principal)


BusinessActorDep = Annotated[BusinessActor, Depends(business_actor)]


async def get_tenant_db(session: SessionDep, actor: BusinessActorDep) -> AsyncSession:
    """The request session, with the tenant already bound for RLS.

    Depends on the *actor* rather than on the business, which is what makes the
    ordering unskippable: taking this session means the membership lookup has
    already happened.

    No teardown — the binding is transaction-local and ends with the unit of work.
    """
    return session


TenantSessionDep = Annotated[AsyncSession, Depends(get_tenant_db)]


# --- authorisation ----------------------------------------------------------
def _coerce(roles: tuple[str | ActingRole, ...]) -> tuple[ActingRole, ...]:
    """Accept plain strings at call sites, fail loudly on a typo.

    ``require_business_role("owner", "manger")`` should break at import, not admit
    nobody at runtime.
    """
    coerced: list[ActingRole] = []
    for role in roles:
        try:
            coerced.append(ActingRole(role))
        except ValueError as exc:
            known = ", ".join(member.value for member in ActingRole)
            msg = f"Unknown role {role!r}. Expected one of: {known}."
            raise ValueError(msg) from exc
    return tuple(coerced)


def _refuse(actor: BusinessActor, *, required: tuple[ActingRole, ...]) -> None:
    """Deny the request as either a 403 or a 404, per the rule in the module docstring."""
    logger.warning(
        "authorization.refused",
        extra={
            "business_id": str(actor.business_id),
            "user_id": str(actor.user_id),
            "actual_role": actor.role.value,
            "required_roles": [role.value for role in required],
            "inside_tenant": actor.is_staff,
        },
    )
    if actor.is_staff:
        # They work here; hiding the resource would be noise, not security.
        raise ForbiddenError("Your role does not permit this action.")
    # Outside the business. Anything other than 404 confirms what is inside it.
    raise NotFoundError(_NO_SUCH_BUSINESS)


def require_business_role(*roles: str | ActingRole) -> Callable[[BusinessActor], BusinessActor]:
    """Build a dependency admitting only the named roles at the business in the path.

    Roles are named exactly rather than as a minimum::

        @router.get("/businesses/{business_slug}/services")
        async def list_services(actor: Annotated[BusinessActor,
                                Depends(require_business_role("owner", "manager"))]) -> ...:

    Exact naming rather than a rank threshold, because ``customer`` sits at the
    bottom of the rank order and a threshold of "customer or better" would admit
    every staff member to a customer-only route. Platform admins pass everything —
    see :meth:`BusinessActor.has_any_role`.
    """
    required = _coerce(roles)

    def check(actor: BusinessActorDep) -> BusinessActor:
        if not actor.has_any_role(*required):
            _refuse(actor, required=required)
        return actor

    return check


def require_self_or_role(
    *roles: str | ActingRole, param: str = MEMBER_ID_PARAM
) -> Callable[[Request, BusinessActor], BusinessActor]:
    """Admit a member acting on their own row, or anyone holding one of ``roles``.

    The rule behind "staff may only edit their own schedule": a barber changes
    their own working hours, a manager changes anybody's. Expressing that as a
    role check alone is impossible — the answer depends on *which* row is being
    addressed, which is in the path, not in the token.

    ``param`` names the path parameter holding the ``business_members`` id.
    """
    required = _coerce(roles)

    def check(request: Request, actor: BusinessActorDep) -> BusinessActor:
        raw = request.path_params.get(param)
        if raw is None:
            msg = f"require_self_or_role expects {{{param}}} in the route path."
            raise RuntimeError(msg)

        try:
            target = UUID(str(raw))
        except ValueError as exc:
            raise BadRequestError("That is not a valid member id.") from exc

        if actor.owns_member(target) or actor.has_any_role(*required):
            return actor

        _refuse(actor, required=required)
        raise AssertionError  # pragma: no cover - _refuse always raises

    return check


OwnerDep = Annotated[BusinessActor, Depends(require_business_role(ActingRole.OWNER))]
ManagerDep = Annotated[
    BusinessActor, Depends(require_business_role(ActingRole.OWNER, ActingRole.MANAGER))
]
StaffDep = Annotated[
    BusinessActor,
    Depends(require_business_role(ActingRole.OWNER, ActingRole.MANAGER, ActingRole.STAFF)),
]
CustomerDep = Annotated[BusinessActor, Depends(require_business_role(ActingRole.CUSTOMER))]
SelfOrManagerDep = Annotated[
    BusinessActor,
    Depends(require_self_or_role(ActingRole.OWNER, ActingRole.MANAGER)),
]


# --- rate limiting ----------------------------------------------------------
def client_ip(request: Request, settings: SettingsDep) -> str:
    """The caller's address, for IP-keyed rate limiting.

    ``X-Forwarded-For`` is only consulted when ``TRUST_PROXY_HEADERS`` is on,
    because any client can send it: trusting it where no proxy overwrites it lets
    an attacker pick a fresh bucket per request and makes the limit decorative.
    The left-most entry is the original client, appended to by each hop.
    """
    if settings.TRUST_PROXY_HEADERS:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def get_rate_limiter(cache: CacheDep) -> RateLimiter:
    """The shared rate limiter."""
    return RateLimiter(cache)


RateLimiterDep = Annotated[RateLimiter, Depends(get_rate_limiter)]


async def enforce_auth_ip_rate_limit(
    ip: Annotated[str, Depends(client_ip)],
    limiter: RateLimiterDep,
    settings: SettingsDep,
) -> None:
    """Cap total auth traffic from one address.

    Registered on the whole auth router, so an endpoint added later is covered by
    default rather than by remembering. The per-identifier limits next to each
    flow are the tight ones; this is the blunt outer bound.
    """
    await limiter.hit(
        bucket="auth_ip",
        identity=ip,
        policy=RateLimit(
            limit=settings.AUTH_IP_RATE_LIMIT,
            window_seconds=settings.AUTH_IP_RATE_WINDOW_SECONDS,
        ),
    )


# --- services ---------------------------------------------------------------
def get_health_service(
    session: SessionDep,
    cache: CacheDep,
    settings: SettingsDep,
) -> HealthService:
    """Assemble the health service from its probes."""
    return HealthService(
        database=HealthRepository(session),
        cache=cache,
        timeout_seconds=settings.HEALTH_CHECK_TIMEOUT_SECONDS,
    )


HealthServiceDep = Annotated[HealthService, Depends(get_health_service)]


def get_notification_sender(settings: SettingsDep) -> NotificationSenderPort:
    """Pick the notification adapter for this environment."""
    return build_notification_sender(settings)


NotificationSenderDep = Annotated[NotificationSenderPort, Depends(get_notification_sender)]


def get_session_store(cache: CacheDep, settings: SettingsDep) -> SessionStore:
    """The Redis-backed refresh-token store."""
    return SessionStore(cache=cache, ttl_seconds=settings.REFRESH_TOKEN_TTL_SECONDS)


def get_otp_service(
    cache: CacheDep,
    notifications: NotificationSenderDep,
    limiter: RateLimiterDep,
    settings: SettingsDep,
) -> OtpService:
    """Assemble the one-time code service from settings."""
    return OtpService(
        cache=cache,
        notifications=notifications,
        limiter=limiter,
        policy=OtpPolicy(
            ttl_seconds=settings.OTP_TTL_SECONDS,
            length=settings.OTP_LENGTH,
            max_attempts=settings.OTP_MAX_ATTEMPTS,
            max_requests=settings.OTP_MAX_REQUESTS,
            request_window_seconds=settings.OTP_REQUEST_WINDOW_SECONDS,
        ),
    )


def get_auth_service(
    session: SessionDep,
    cache: CacheDep,
    otp: Annotated[OtpService, Depends(get_otp_service)],
    sessions: Annotated[SessionStore, Depends(get_session_store)],
    notifications: NotificationSenderDep,
    limiter: RateLimiterDep,
    settings: SettingsDep,
) -> AuthService:
    """Assemble the auth service.

    Takes the *unbound* session deliberately: authentication runs before any
    business is known, and onboarding creates the tenant it then binds.
    """
    return AuthService(
        identities=IdentityRepository(session),
        businesses=BusinessRepository(session),
        registrations=RegistrationRepository(session),
        sessions=sessions,
        otp=otp,
        resets=PasswordResetTokens(cache=cache, ttl_seconds=settings.PASSWORD_RESET_TTL_SECONDS),
        limiter=limiter,
        notifications=notifications,
        settings=settings,
    )


AuthServiceDep = Annotated[AuthService, Depends(get_auth_service)]


def get_member_service(session: TenantSessionDep, actor: BusinessActorDep) -> MemberService:
    """Assemble the roster service, scoped to the business in the path.

    Takes :data:`TenantSessionDep`, so RLS is live and the membership check has
    already run by the time this is constructed.
    """
    return MemberService(members=MembershipRepository(session, actor.business_id))


MemberServiceDep = Annotated[MemberService, Depends(get_member_service)]
