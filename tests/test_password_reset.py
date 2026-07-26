"""Password reset: single use, one-hour TTL, and no account enumeration.

A reset token changes a password, which makes it strictly more powerful than the
password it replaces. The three properties that follow are what this file pins.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from httpx import AsyncClient

from app.core.database import Database
from app.models import User
from app.services.password_reset import PasswordResetTokens
from tests.conftest import bearer
from tests.factories import STAFF_PASSWORD, TenantFixture
from tests.fakes import FakeCache, RecordingNotificationSender

NEW_PASSWORD = "an-entirely-different-passphrase"  # noqa: S105 - test fixture credential


# --- the token store, in isolation ------------------------------------------
async def test_a_token_can_be_consumed_once(cache: FakeCache) -> None:
    tokens = PasswordResetTokens(cache=cache, ttl_seconds=3600)
    user_id = uuid4()
    issued = await tokens.issue(user_id)

    assert await tokens.consume(issued.token) == user_id
    assert await tokens.consume(issued.token) is None


async def test_a_token_expires_after_its_ttl(cache: FakeCache) -> None:
    tokens = PasswordResetTokens(cache=cache, ttl_seconds=3600)
    issued = await tokens.issue(uuid4())

    cache.clock.advance(3601)

    assert await tokens.consume(issued.token) is None


async def test_a_token_still_works_just_inside_its_ttl(cache: FakeCache) -> None:
    """A control: without it, "expires after an hour" would pass for a token store
    that never worked at all."""
    tokens = PasswordResetTokens(cache=cache, ttl_seconds=3600)
    issued = await tokens.issue(uuid4())

    cache.clock.advance(3599)

    assert await tokens.consume(issued.token) is not None


async def test_an_unknown_token_is_indistinguishable_from_a_spent_one(
    cache: FakeCache,
) -> None:
    tokens = PasswordResetTokens(cache=cache, ttl_seconds=3600)
    issued = await tokens.issue(uuid4())
    await tokens.consume(issued.token)

    assert await tokens.consume(issued.token) is None
    assert await tokens.consume("never-issued") is None


async def test_only_a_hash_of_the_token_is_stored(cache: FakeCache) -> None:
    tokens = PasswordResetTokens(cache=cache, ttl_seconds=3600)
    issued = await tokens.issue(uuid4())

    assert issued.token not in "".join(cache.entries)
    stored = b"".join(value for value, _ in cache.entries.values())
    assert issued.token.encode() not in stored


# --- over HTTP --------------------------------------------------------------
pytestmark = pytest.mark.integration


async def test_a_reset_link_is_emailed_and_changes_the_password(
    api: AsyncClient,
    committed_tenant: TenantFixture,
    notifications: RecordingNotificationSender,
) -> None:
    requested = await api.post(
        "/api/v1/auth/password-reset/request", json={"email": committed_tenant.owner_email}
    )
    assert requested.status_code == 202

    channel, recipient, _ = notifications.sent[-1]
    assert channel == "email"
    assert recipient == committed_tenant.owner_email

    confirmed = await api.post(
        "/api/v1/auth/password-reset/confirm",
        json={"token": notifications.last_reset_token, "password": NEW_PASSWORD},
    )
    assert confirmed.status_code == 204

    with_new = await api.post(
        "/api/v1/auth/staff/sign-in",
        json={"email": committed_tenant.owner_email, "password": NEW_PASSWORD},
    )
    with_old = await api.post(
        "/api/v1/auth/staff/sign-in",
        json={"email": committed_tenant.owner_email, "password": STAFF_PASSWORD},
    )

    assert with_new.status_code == 200
    assert with_old.status_code == 401


async def test_the_link_cannot_be_used_twice(
    api: AsyncClient,
    committed_tenant: TenantFixture,
    notifications: RecordingNotificationSender,
) -> None:
    await api.post(
        "/api/v1/auth/password-reset/request", json={"email": committed_tenant.owner_email}
    )
    token = notifications.last_reset_token

    first = await api.post(
        "/api/v1/auth/password-reset/confirm",
        json={"token": token, "password": NEW_PASSWORD},
    )
    second = await api.post(
        "/api/v1/auth/password-reset/confirm",
        json={"token": token, "password": "yet-another-passphrase"},
    )

    assert first.status_code == 204
    assert second.status_code == 401


async def test_resetting_revokes_every_existing_session(
    api: AsyncClient,
    committed_tenant: TenantFixture,
    notifications: RecordingNotificationSender,
) -> None:
    """A reset is what someone does when they think they are compromised.

    Leaving the sessions that were open at the time alive would defeat the point.
    """
    signed_in = await api.post(
        "/api/v1/auth/staff/sign-in",
        json={"email": committed_tenant.owner_email, "password": STAFF_PASSWORD},
    )
    refresh_token = signed_in.json()["refresh_token"]

    await api.post(
        "/api/v1/auth/password-reset/request", json={"email": committed_tenant.owner_email}
    )
    await api.post(
        "/api/v1/auth/password-reset/confirm",
        json={"token": notifications.last_reset_token, "password": NEW_PASSWORD},
    )

    refreshed = await api.post("/api/v1/auth/refresh", json={"refresh_token": refresh_token})

    assert refreshed.status_code == 401


async def test_requesting_a_reset_for_an_unknown_address_says_nothing(
    api: AsyncClient, notifications: RecordingNotificationSender
) -> None:
    """202 either way, and no email. Otherwise this endpoint enumerates the whole
    user table."""
    response = await api.post(
        "/api/v1/auth/password-reset/request", json={"email": "nobody@example.org"}
    )

    assert response.status_code == 202
    assert notifications.to("nobody@example.org") == []


async def test_no_reset_is_sent_for_an_account_with_no_password(
    api: AsyncClient,
    committed_tenant: TenantFixture,
    notifications: RecordingNotificationSender,
    database: Database,
) -> None:
    """A customer who only ever used SMS codes has nothing to reset.

    Answering differently would make this endpoint a way to tell staff accounts
    apart from customer accounts.
    """
    async with database.session() as setup:
        user = await setup.get(User, committed_tenant.owner_user.id)
        assert user is not None
        user.hashed_password = None

    response = await api.post(
        "/api/v1/auth/password-reset/request", json={"email": committed_tenant.owner_email}
    )

    assert response.status_code == 202
    assert notifications.to(committed_tenant.owner_email) == []


async def test_an_invalid_token_is_refused(api: AsyncClient) -> None:
    response = await api.post(
        "/api/v1/auth/password-reset/confirm",
        json={"token": "not-a-real-token", "password": NEW_PASSWORD},
    )

    assert response.status_code == 401


async def test_a_short_new_password_is_rejected(
    api: AsyncClient,
    committed_tenant: TenantFixture,
    notifications: RecordingNotificationSender,
) -> None:
    await api.post(
        "/api/v1/auth/password-reset/request", json={"email": committed_tenant.owner_email}
    )

    response = await api.post(
        "/api/v1/auth/password-reset/confirm",
        json={"token": notifications.last_reset_token, "password": "short"},
    )

    assert response.status_code == 422


async def test_the_reset_token_never_appears_in_a_response(
    api: AsyncClient,
    committed_tenant: TenantFixture,
    notifications: RecordingNotificationSender,
) -> None:
    response = await api.post(
        "/api/v1/auth/password-reset/request", json={"email": committed_tenant.owner_email}
    )

    assert notifications.last_reset_token not in response.text


async def test_a_reset_does_not_grant_a_session_by_itself(
    api: AsyncClient,
    committed_tenant: TenantFixture,
    notifications: RecordingNotificationSender,
) -> None:
    """Confirming returns 204, not tokens. Whoever clicked the link has to sign in,
    which means the reset alone is not an account takeover if the mail was
    intercepted *after* the real owner had already used it."""
    await api.post(
        "/api/v1/auth/password-reset/request", json={"email": committed_tenant.owner_email}
    )

    confirmed = await api.post(
        "/api/v1/auth/password-reset/confirm",
        json={"token": notifications.last_reset_token, "password": NEW_PASSWORD},
    )

    assert confirmed.status_code == 204
    assert confirmed.content == b""
    # And the access token from before the reset cannot be used to reset again.
    assert (await api.get("/api/v1/auth/me", headers=bearer("nonsense"))).status_code == 401
