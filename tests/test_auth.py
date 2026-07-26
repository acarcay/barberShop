"""Authentication, end to end.

Real database, real tokens, real HTTP. The flows are short enough that testing
them through the API is cheaper than mocking the seams, and it covers the
dependency wiring at the same time.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import jwt
import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select

from app.core.database import Database
from app.models import User
from tests.conftest import bearer, sign_in
from tests.factories import STAFF_PASSWORD, TenantFixture
from tests.fakes import RecordingNotificationSender

pytestmark = pytest.mark.integration

OTP_PHONE_PREFIX = "+90599990"
"""Numbers used by the one-time code tests. Cleaned up by ``otp_cleanup``."""


@pytest.fixture(autouse=True)
async def otp_cleanup(database: Database) -> Any:
    """Remove users the code flow created, so a rerun starts clean.

    Those users are created by the application's own transaction, not by a
    fixture, so nothing else rolls them back — and their unique phone number would
    collide on the next run.
    """
    yield
    async with database.session() as teardown:
        await teardown.execute(delete(User).where(User.phone_e164.like(f"{OTP_PHONE_PREFIX}%")))


# --- staff sign-in ----------------------------------------------------------
async def test_staff_sign_in_returns_a_session(
    api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    response = await api.post(
        "/api/v1/auth/staff/sign-in",
        json={"email": committed_tenant.owner_email, "password": STAFF_PASSWORD},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["access_token"]
    assert body["refresh_token"]
    assert body["token_type"] == "Bearer"  # noqa: S105 - the RFC 6750 scheme name


async def test_the_token_identifies_the_user_without_naming_a_business(
    api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    """A session is an identity, not a tenant. ``/me`` has no business to report."""
    token = await sign_in(api, committed_tenant.owner_email)

    me = await api.get("/api/v1/auth/me", headers=bearer(token))

    assert me.status_code == 200
    body = me.json()
    assert body["user_id"] == str(committed_tenant.owner_user.id)
    assert body["is_platform_admin"] is False
    assert "business_id" not in body
    assert "role" not in body


async def test_the_email_is_matched_case_insensitively(
    api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    """Or the same person has two accounts depending on how they typed it."""
    response = await api.post(
        "/api/v1/auth/staff/sign-in",
        json={"email": committed_tenant.owner_email.upper(), "password": STAFF_PASSWORD},
    )

    assert response.status_code == 200


async def test_the_wrong_password_is_refused(
    api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    response = await api.post(
        "/api/v1/auth/staff/sign-in",
        json={"email": committed_tenant.owner_email, "password": "not-the-password"},
    )

    assert response.status_code == 401


async def test_an_unknown_address_is_refused_identically(
    api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    """Same status and same wording, or the endpoint tells you who has an account."""
    wrong_password = await api.post(
        "/api/v1/auth/staff/sign-in",
        json={"email": committed_tenant.owner_email, "password": "not-the-password"},
    )
    unknown = await api.post(
        "/api/v1/auth/staff/sign-in",
        json={"email": "nobody@example.org", "password": "not-the-password"},
    )

    assert wrong_password.status_code == unknown.status_code == 401
    assert wrong_password.json()["detail"] == unknown.json()["detail"]


async def test_a_deactivated_account_is_refused_identically(
    api: AsyncClient, committed_tenant: TenantFixture, database: Database
) -> None:
    async with database.session() as setup:
        user = await setup.get(User, committed_tenant.owner_user.id)
        assert user is not None
        user.is_active = False

    response = await api.post(
        "/api/v1/auth/staff/sign-in",
        json={"email": committed_tenant.owner_email, "password": STAFF_PASSWORD},
    )

    assert response.status_code == 401
    assert response.json()["detail"] == "Those sign-in details are not correct."


async def test_a_customer_with_no_password_cannot_sign_in_with_one(
    api: AsyncClient, committed_tenant: TenantFixture, database: Database
) -> None:
    """A null password hash must not be satisfiable by any input."""
    async with database.session() as setup:
        user = await setup.get(User, committed_tenant.owner_user.id)
        assert user is not None
        user.hashed_password = None

    response = await api.post(
        "/api/v1/auth/staff/sign-in",
        json={"email": committed_tenant.owner_email, "password": ""},
    )

    assert response.status_code in {401, 422}


# --- one-time codes ---------------------------------------------------------
async def test_a_customer_signs_in_with_a_one_time_code(
    api: AsyncClient, notifications: RecordingNotificationSender, database: Database
) -> None:
    phone = f"{OTP_PHONE_PREFIX}001"

    requested = await api.post("/api/v1/auth/otp/request", json={"phone_e164": phone})
    assert requested.status_code == 202

    verified = await api.post(
        "/api/v1/auth/otp/verify",
        json={"phone_e164": phone, "code": notifications.last_code, "full_name": "Yeni Müşteri"},
    )

    assert verified.status_code == 200, verified.text
    me = await api.get("/api/v1/auth/me", headers=bearer(verified.json()["access_token"]))
    assert me.status_code == 200

    async with database.session() as check:
        created = await check.scalar(select(User).where(User.phone_e164 == phone))
        assert created is not None
        assert created.full_name == "Yeni Müşteri"
        # No password, and no membership anywhere: holding the number is the whole
        # of what this account is.
        assert created.hashed_password is None


async def test_requesting_a_code_never_reveals_whether_the_number_is_known(
    api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    known = await api.post(
        "/api/v1/auth/otp/request",
        json={"phone_e164": committed_tenant.owner_user.phone_e164},
    )
    unknown = await api.post(
        "/api/v1/auth/otp/request", json={"phone_e164": f"{OTP_PHONE_PREFIX}777"}
    )

    assert known.status_code == unknown.status_code == 202
    assert known.text == unknown.text


async def test_a_wrong_code_is_refused(
    api: AsyncClient, notifications: RecordingNotificationSender
) -> None:
    phone = f"{OTP_PHONE_PREFIX}002"
    await api.post("/api/v1/auth/otp/request", json={"phone_e164": phone})

    response = await api.post(
        "/api/v1/auth/otp/verify", json={"phone_e164": phone, "code": "000000"}
    )

    assert response.status_code == 401


async def test_a_code_cannot_be_used_twice(
    api: AsyncClient, notifications: RecordingNotificationSender
) -> None:
    """Single use, or a code left in an SMS inbox stays a password."""
    phone = f"{OTP_PHONE_PREFIX}003"
    await api.post("/api/v1/auth/otp/request", json={"phone_e164": phone})
    payload = {"phone_e164": phone, "code": notifications.last_code}

    first = await api.post("/api/v1/auth/otp/verify", json=payload)
    second = await api.post("/api/v1/auth/otp/verify", json=payload)

    assert first.status_code == 200
    assert second.status_code == 401


async def test_the_code_never_appears_in_the_response(
    api: AsyncClient, notifications: RecordingNotificationSender
) -> None:
    phone = f"{OTP_PHONE_PREFIX}004"

    response = await api.post("/api/v1/auth/otp/request", json={"phone_e164": phone})

    assert notifications.last_code not in response.text


async def test_verifying_a_code_that_was_never_issued_is_refused(api: AsyncClient) -> None:
    response = await api.post(
        "/api/v1/auth/otp/verify",
        json={"phone_e164": f"{OTP_PHONE_PREFIX}005", "code": "123456"},
    )

    assert response.status_code == 401


# --- sessions ---------------------------------------------------------------
async def test_signing_out_ends_the_session(
    api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    tokens = await api.post(
        "/api/v1/auth/staff/sign-in",
        json={"email": committed_tenant.owner_email, "password": STAFF_PASSWORD},
    )
    refresh_token = tokens.json()["refresh_token"]

    signed_out = await api.post("/api/v1/auth/sign-out", json={"refresh_token": refresh_token})
    reused = await api.post("/api/v1/auth/refresh", json={"refresh_token": refresh_token})

    assert signed_out.status_code == 204
    assert reused.status_code == 401


async def test_signing_out_an_unknown_token_still_succeeds(api: AsyncClient) -> None:
    """Sign-out is not a place to learn whether a token was real."""
    response = await api.post("/api/v1/auth/sign-out", json={"refresh_token": "never-issued"})

    assert response.status_code == 204


async def test_sign_out_everywhere_ends_every_session(
    api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    """Two devices, one "log me out". Both go."""
    first = await api.post(
        "/api/v1/auth/staff/sign-in",
        json={"email": committed_tenant.owner_email, "password": STAFF_PASSWORD},
    )
    second = await api.post(
        "/api/v1/auth/staff/sign-in",
        json={"email": committed_tenant.owner_email, "password": STAFF_PASSWORD},
    )

    ended = await api.post(
        "/api/v1/auth/sign-out-everywhere",
        headers=bearer(second.json()["access_token"]),
    )
    assert ended.status_code == 204

    for response in (first, second):
        replayed = await api.post(
            "/api/v1/auth/refresh", json={"refresh_token": response.json()["refresh_token"]}
        )
        assert replayed.status_code == 401


async def test_the_refresh_token_is_never_stored_in_the_clear(
    api: AsyncClient, committed_tenant: TenantFixture, cache: Any
) -> None:
    tokens = await api.post(
        "/api/v1/auth/staff/sign-in",
        json={"email": committed_tenant.owner_email, "password": STAFF_PASSWORD},
    )
    refresh_token = tokens.json()["refresh_token"]

    stored = b"".join(value for value, _ in cache.entries.values())
    assert refresh_token.encode() not in stored
    assert refresh_token not in "".join(cache.entries)


# --- tokens -----------------------------------------------------------------
async def test_a_request_without_a_token_is_refused(api: AsyncClient) -> None:
    response = await api.get("/api/v1/auth/me")

    assert response.status_code == 401
    assert response.json()["code"] == "unauthorized"


async def test_a_tampered_token_is_refused(
    api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    token = await sign_in(api, committed_tenant.owner_email)

    response = await api.get("/api/v1/auth/me", headers=bearer(f"{token}tampered"))

    assert response.status_code == 401


async def test_a_token_signed_with_another_key_is_refused(api: AsyncClient) -> None:
    """Forging the platform-admin claim requires the secret, which is the point."""
    forged = jwt.encode(
        {
            "sub": str(uuid4()),
            "adm": True,
            "typ": "access",
            "jti": str(uuid4()),
            "iat": 1893456000,
            "exp": 4102444800,
        },
        "not-the-servers-secret-padded-past-thirty-two-bytes",
        algorithm="HS256",
    )

    response = await api.get("/api/v1/auth/me", headers=bearer(forged))

    assert response.status_code == 401


async def test_a_refresh_token_is_not_an_access_token(
    api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    """The two are different kinds of secret and must not be interchangeable."""
    tokens = await api.post(
        "/api/v1/auth/staff/sign-in",
        json={"email": committed_tenant.owner_email, "password": STAFF_PASSWORD},
    )

    response = await api.get("/api/v1/auth/me", headers=bearer(tokens.json()["refresh_token"]))

    assert response.status_code == 401
