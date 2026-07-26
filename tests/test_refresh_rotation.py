"""Refresh-token rotation and reuse detection.

The property under test is not "rotation issues a new token" — that is easy and
uninteresting. It is that **a token can be spent exactly once, and spending one
twice costs the whole family its sessions.**

Split deliberately across two levels. The unit tests drive
:class:`~app.services.sessions.SessionStore` directly, because the interesting
cases (a concurrent double-spend, a replay days later, a revoked family) are
awkward to stage over HTTP. The integration tests then prove the same behaviour
survives the wiring.
"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from httpx import AsyncClient

from app.services.sessions import RotationOutcome, SessionStore
from tests.conftest import bearer
from tests.factories import STAFF_PASSWORD, TenantFixture
from tests.fakes import FakeCache

TTL = 60 * 60 * 24 * 30


@pytest.fixture
def store(cache: FakeCache) -> SessionStore:
    return SessionStore(cache=cache, ttl_seconds=TTL)


# --- the store ---------------------------------------------------------------
async def test_a_token_rotates_into_a_new_one_in_the_same_family(store: SessionStore) -> None:
    user_id = uuid4()
    issued = await store.start_session(user_id)

    result = await store.rotate(issued.token)

    assert result.outcome is RotationOutcome.ROTATED
    assert result.issued is not None
    assert result.issued.token != issued.token
    # Same family: rotation continues a session, it does not start one.
    assert result.issued.family_id == issued.family_id
    assert result.issued.user_id == user_id


async def test_a_rotated_token_cannot_be_spent_again(store: SessionStore) -> None:
    issued = await store.start_session(uuid4())
    await store.rotate(issued.token)

    replayed = await store.rotate(issued.token)

    assert replayed.outcome is RotationOutcome.REPLAYED
    assert replayed.issued is None


async def test_replay_revokes_the_whole_family(store: SessionStore) -> None:
    """The successor dies too. That is what makes replay a *session* ending event.

    Revoking only the replayed token would leave whoever holds the live successor
    signed in — and there is no way to know whether that is the thief or the
    victim.
    """
    issued = await store.start_session(uuid4())
    rotated = await store.rotate(issued.token)
    assert rotated.issued is not None

    await store.rotate(issued.token)

    successor = await store.rotate(rotated.issued.token)
    assert successor.outcome is RotationOutcome.UNKNOWN
    assert successor.issued is None


async def test_replay_is_detected_long_after_the_token_was_retired(
    store: SessionStore, cache: FakeCache
) -> None:
    """The spend marker outlives the token, or a delayed replay looks like a typo."""
    issued = await store.start_session(uuid4())
    await store.rotate(issued.token)
    cache.clock.advance(60 * 60 * 24 * 7)

    replayed = await store.rotate(issued.token)

    assert replayed.outcome is RotationOutcome.REPLAYED


async def test_two_concurrent_rotations_produce_exactly_one_session(
    store: SessionStore,
) -> None:
    """The whole reason rotation goes through an atomic spend marker.

    Without it both callers read "not yet rotated" and both are issued a
    successor, and one leaked secret becomes two live sessions.
    """
    issued = await store.start_session(uuid4())

    first, second = await asyncio.gather(store.rotate(issued.token), store.rotate(issued.token))

    outcomes = {first.outcome, second.outcome}
    assert outcomes == {RotationOutcome.ROTATED, RotationOutcome.REPLAYED}

    # And the winner's successor is dead too: the loser revoked the family.
    winner = first if first.issued is not None else second
    assert winner.issued is not None
    assert (await store.rotate(winner.issued.token)).issued is None


async def test_an_unknown_token_is_not_treated_as_a_replay(store: SessionStore) -> None:
    """A control. Without this the REPLAYED assertions above could pass vacuously.

    If every failure were reported as a replay, the tests that assert REPLAYED
    would prove nothing about detection. A token that was never issued has to come
    back UNKNOWN.
    """
    result = await store.rotate("this-was-never-issued")

    assert result.outcome is RotationOutcome.UNKNOWN


async def test_an_expired_token_cannot_be_rotated(store: SessionStore, cache: FakeCache) -> None:
    issued = await store.start_session(uuid4())

    cache.clock.advance(TTL + 1)

    assert (await store.rotate(issued.token)).outcome is RotationOutcome.UNKNOWN


async def test_signing_out_revokes_the_family_not_just_the_token(
    store: SessionStore,
) -> None:
    """Otherwise a client that had already rotated keeps refreshing after sign-out."""
    issued = await store.start_session(uuid4())
    rotated = await store.rotate(issued.token)
    assert rotated.issued is not None

    assert await store.revoke_token(rotated.issued.token) is True

    assert (await store.rotate(rotated.issued.token)).issued is None


async def test_revoking_all_sessions_spans_families(store: SessionStore) -> None:
    user_id = uuid4()
    phone = await store.start_session(user_id)
    laptop = await store.start_session(user_id)

    revoked = await store.revoke_all_for(user_id)

    assert revoked == 2
    assert (await store.rotate(phone.token)).issued is None
    assert (await store.rotate(laptop.token)).issued is None


async def test_one_users_sign_out_does_not_touch_another(store: SessionStore) -> None:
    mine = await store.start_session(uuid4())
    theirs = await store.start_session(uuid4())

    await store.revoke_all_for(mine.user_id)

    assert (await store.rotate(theirs.token)).outcome is RotationOutcome.ROTATED


# --- over HTTP ---------------------------------------------------------------
pytestmark_integration = pytest.mark.integration


@pytest.mark.integration
async def test_a_refresh_token_can_be_exchanged_once_over_http(
    api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    tokens = await api.post(
        "/api/v1/auth/staff/sign-in",
        json={"email": committed_tenant.owner_email, "password": STAFF_PASSWORD},
    )
    original = tokens.json()["refresh_token"]

    refreshed = await api.post("/api/v1/auth/refresh", json={"refresh_token": original})

    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["refresh_token"] != original
    # The new access token works.
    me = await api.get("/api/v1/auth/me", headers=bearer(refreshed.json()["access_token"]))
    assert me.status_code == 200


@pytest.mark.integration
async def test_replaying_a_refresh_token_forces_re_login(
    api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    """Reuse means the secret leaked, so every token in the family stops working."""
    tokens = await api.post(
        "/api/v1/auth/staff/sign-in",
        json={"email": committed_tenant.owner_email, "password": STAFF_PASSWORD},
    )
    original = tokens.json()["refresh_token"]
    rotated = await api.post("/api/v1/auth/refresh", json={"refresh_token": original})
    assert rotated.status_code == 200

    replayed = await api.post("/api/v1/auth/refresh", json={"refresh_token": original})
    assert replayed.status_code == 401

    successor = await api.post(
        "/api/v1/auth/refresh", json={"refresh_token": rotated.json()["refresh_token"]}
    )
    assert successor.status_code == 401

    # Signing in again is the only way back, and it works.
    recovered = await api.post(
        "/api/v1/auth/staff/sign-in",
        json={"email": committed_tenant.owner_email, "password": STAFF_PASSWORD},
    )
    assert recovered.status_code == 200


@pytest.mark.integration
async def test_replay_and_an_unknown_token_are_indistinguishable_to_the_caller(
    api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    """The server acts very differently in the two cases and must not say so."""
    tokens = await api.post(
        "/api/v1/auth/staff/sign-in",
        json={"email": committed_tenant.owner_email, "password": STAFF_PASSWORD},
    )
    original = tokens.json()["refresh_token"]
    await api.post("/api/v1/auth/refresh", json={"refresh_token": original})

    replayed = await api.post("/api/v1/auth/refresh", json={"refresh_token": original})
    unknown = await api.post("/api/v1/auth/refresh", json={"refresh_token": "never-issued"})

    assert replayed.status_code == unknown.status_code == 401
    assert replayed.json()["detail"] == unknown.json()["detail"]
