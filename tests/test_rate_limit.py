"""Rate limiting: the limiter itself, and its application to the auth surface.

Two keys per attempt, and the tests below are mostly about the *interaction*
between them: an identifier limit that a botnet can sidestep by spraying one guess
each at a million accounts is not a limit, and an IP limit that one office can
trip for all its colleagues is a denial of service you built yourself.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.core.database import Database
from app.core.dependencies import (
    get_app_settings,
    get_cache,
    get_database,
    get_notification_sender,
)
from app.core.exceptions import RateLimitedError
from app.main import create_app
from app.services.rate_limit import RateLimit, RateLimiter
from tests.factories import STAFF_PASSWORD, TenantFixture
from tests.fakes import FakeCache, RecordingNotificationSender

POLICY = RateLimit(limit=3, window_seconds=60)


@pytest.fixture
def limiter(cache: FakeCache) -> RateLimiter:
    return RateLimiter(cache)


# --- the limiter ------------------------------------------------------------
async def test_attempts_up_to_the_limit_are_allowed(limiter: RateLimiter) -> None:
    for expected in range(1, POLICY.limit + 1):
        assert await limiter.hit(bucket="b", identity="a", policy=POLICY) == expected


async def test_the_attempt_past_the_limit_is_refused(limiter: RateLimiter) -> None:
    for _ in range(POLICY.limit):
        await limiter.hit(bucket="b", identity="a", policy=POLICY)

    with pytest.raises(RateLimitedError):
        await limiter.hit(bucket="b", identity="a", policy=POLICY)


async def test_buckets_are_independent(limiter: RateLimiter) -> None:
    """Spending the sign-in allowance must not close the reset endpoint."""
    for _ in range(POLICY.limit):
        await limiter.hit(bucket="sign_in", identity="a", policy=POLICY)

    await limiter.hit(bucket="reset", identity="a", policy=POLICY)


async def test_identities_are_independent(limiter: RateLimiter) -> None:
    for _ in range(POLICY.limit):
        await limiter.hit(bucket="b", identity="one", policy=POLICY)

    await limiter.hit(bucket="b", identity="two", policy=POLICY)


async def test_identities_are_matched_case_insensitively(limiter: RateLimiter) -> None:
    """Or an attacker gets a fresh allowance per capitalisation of the same email."""
    for _ in range(POLICY.limit):
        await limiter.hit(bucket="b", identity="Ada@Example.org", policy=POLICY)

    with pytest.raises(RateLimitedError):
        await limiter.hit(bucket="b", identity="ada@example.org", policy=POLICY)


async def test_the_identifier_is_not_stored_in_the_key(
    limiter: RateLimiter, cache: FakeCache
) -> None:
    """An operator running KEYS should not be reading a list of who tried to sign in."""
    await limiter.hit(bucket="b", identity="ada@example.org", policy=POLICY)

    assert "ada@example.org" not in "".join(cache.entries)


async def test_the_window_expires(limiter: RateLimiter, cache: FakeCache) -> None:
    for _ in range(POLICY.limit):
        await limiter.hit(bucket="b", identity="a", policy=POLICY)

    cache.clock.advance(POLICY.window_seconds + 1)

    await limiter.hit(bucket="b", identity="a", policy=POLICY)


async def test_a_reset_clears_the_bucket(limiter: RateLimiter) -> None:
    for _ in range(POLICY.limit):
        await limiter.hit(bucket="b", identity="a", policy=POLICY)

    await limiter.reset(bucket="b", identity="a")

    await limiter.hit(bucket="b", identity="a", policy=POLICY)


async def test_every_key_is_counted_even_when_one_is_already_full(
    limiter: RateLimiter,
) -> None:
    """``hit_all`` must not let a caller dodge the IP count by picking an
    identifier that is already blocked."""
    for _ in range(POLICY.limit + 1):
        with contextlib.suppress(RateLimitedError):
            await limiter.hit(bucket="b", identity="blocked", policy=POLICY)

    with pytest.raises(RateLimitedError):
        await limiter.hit_all(bucket="b", identities=("blocked", "fresh-ip"), policy=POLICY)

    # The second key was counted despite the first having tripped.
    assert await limiter.hit(bucket="b", identity="fresh-ip", policy=POLICY) == 2


@pytest.mark.parametrize(("limit", "window"), [(0, 60), (3, 0), (-1, -1)])
def test_a_nonsensical_policy_is_rejected_at_construction(limit: int, window: int) -> None:
    """A limit of zero would lock everyone out permanently; better to fail at import."""
    with pytest.raises(ValueError, match="positive"):
        RateLimit(limit=limit, window_seconds=window)


# --- applied to the auth router ---------------------------------------------
pytestmark = pytest.mark.integration

IP_LIMIT = 4


@pytest.fixture
async def throttled_api(
    database: Database,
    cache: FakeCache,
    notifications: RecordingNotificationSender,
) -> AsyncIterator[AsyncClient]:
    """An app whose per-IP auth limit is small enough to trip in a test.

    The real default is 60 per 5 minutes — deliberately generous, because the
    bucket is shared by everyone behind one NAT.
    """
    # The dependency graph reads settings through get_app_settings, so that is
    # the seam to override — a Settings passed to create_app would only reach
    # the middleware.
    settings = Settings(AUTH_IP_RATE_LIMIT=IP_LIMIT)

    app: FastAPI = create_app()
    app.state.database = database
    app.dependency_overrides[get_app_settings] = lambda: settings
    app.dependency_overrides[get_database] = lambda: database
    app.dependency_overrides[get_cache] = lambda: cache
    app.dependency_overrides[get_notification_sender] = lambda: notifications

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as http:
        yield http
    app.dependency_overrides.clear()


async def test_every_auth_endpoint_shares_the_per_ip_limit(
    throttled_api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    """Registered on the router, so mixing endpoints does not buy more attempts."""
    payload = {"email": committed_tenant.owner_email, "password": "wrong-password"}

    statuses = []
    for index in range(IP_LIMIT + 2):
        # Alternating endpoints: the IP bucket is shared across the whole router.
        if index % 2:
            response = await throttled_api.post("/api/v1/auth/staff/sign-in", json=payload)
        else:
            response = await throttled_api.post(
                "/api/v1/auth/otp/request", json={"phone_e164": "+905999123456"}
            )
        statuses.append(response.status_code)

    assert 429 in statuses
    assert statuses[-1] == 429


async def test_the_ip_limit_applies_before_credentials_are_checked(
    throttled_api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    """A router-level dependency runs before the handler, so a correct password
    does not get a free pass once the IP is over its budget."""
    for _ in range(IP_LIMIT):
        await throttled_api.post(
            "/api/v1/auth/staff/sign-in",
            json={"email": committed_tenant.owner_email, "password": "wrong-password"},
        )

    response = await throttled_api.post(
        "/api/v1/auth/staff/sign-in",
        json={"email": committed_tenant.owner_email, "password": STAFF_PASSWORD},
    )

    assert response.status_code == 429


async def test_repeated_wrong_passwords_are_refused_per_address(
    api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    """The per-identifier limit, on the unthrottled app: five attempts per address.

    Password sign-in is the one place an attacker tests guesses against a
    low-entropy secret, so this is the tightest limit in the system.
    """
    statuses = []
    for _ in range(6):
        response = await api.post(
            "/api/v1/auth/staff/sign-in",
            json={"email": committed_tenant.owner_email, "password": "wrong-password"},
        )
        statuses.append(response.status_code)

    assert statuses[:5] == [401] * 5
    assert statuses[5] == 429


async def test_a_successful_sign_in_clears_the_failed_attempts(
    api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    """Proving the password is evidence the caller was not guessing.

    Without the reset, a user who mistyped four times would carry that history into
    a session they legitimately hold.
    """
    for _ in range(4):
        await api.post(
            "/api/v1/auth/staff/sign-in",
            json={"email": committed_tenant.owner_email, "password": "wrong-password"},
        )

    good = await api.post(
        "/api/v1/auth/staff/sign-in",
        json={"email": committed_tenant.owner_email, "password": STAFF_PASSWORD},
    )
    assert good.status_code == 200

    # The bucket was cleared, so a fresh run of wrong guesses gets 401 not 429.
    again = await api.post(
        "/api/v1/auth/staff/sign-in",
        json={"email": committed_tenant.owner_email, "password": "wrong-password"},
    )
    assert again.status_code == 401


async def test_one_address_being_locked_does_not_lock_another(
    api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    for _ in range(6):
        await api.post(
            "/api/v1/auth/staff/sign-in",
            json={"email": committed_tenant.owner_email, "password": "wrong-password"},
        )

    other = await api.post(
        "/api/v1/auth/staff/sign-in",
        json={"email": committed_tenant.staff_email, "password": STAFF_PASSWORD},
    )

    assert other.status_code == 200


async def test_a_rate_limited_response_is_a_problem_document(
    api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    for _ in range(6):
        response = await api.post(
            "/api/v1/auth/staff/sign-in",
            json={"email": committed_tenant.owner_email, "password": "wrong-password"},
        )

    assert response.status_code == 429
    body = response.json()
    assert body["code"] == "rate_limited"
    assert body["retry_after_seconds"] > 0
    # The message must not say which bucket tripped, or it tells a caller their
    # guess was close to something real.
    assert committed_tenant.owner_email not in response.text
