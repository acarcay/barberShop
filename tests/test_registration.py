"""Business registration: one transaction, and slugs that do not collide.

Two things worth pinning. The **atomicity**: a user with no business would block
their own email on a retry, and a business with no owner is invisible to every
endpoint that requires a membership, so all three rows land or none do. And the
**slug allocation**, which has to survive Turkish names, duplicate names, and the
race that a pre-check cannot see.
"""

from __future__ import annotations

import re

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select

from app.core.database import Database
from app.models import ActingRole, Business, BusinessMember, MemberRole, User
from app.services.slugs import MAX_SLUG_LENGTH, slugify
from tests.conftest import bearer

pytestmark = pytest.mark.integration

EMAIL = "kurucu@yenisalon.example"
PASSWORD = "a-perfectly-long-passphrase"  # noqa: S105 - test fixture credential


def _payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "business_name": "Şişli Güzellik Merkezi",
        "owner_name": "Ayşe Yıldırım",
        "email": EMAIL,
        "password": PASSWORD,
    }
    payload.update(overrides)
    return payload


@pytest.fixture(autouse=True)
async def registration_cleanup(database: Database) -> object:
    """Remove anything registration created. It commits, so nothing else will."""
    yield
    async with database.session() as teardown:
        emails = await teardown.execute(
            select(User.id).where(User.email.like("%@yenisalon.example"))
        )
        user_ids = list(emails.scalars())
        if user_ids:
            memberships = await teardown.execute(
                select(BusinessMember.business_id).where(BusinessMember.user_id.in_(user_ids))
            )
            business_ids = list(memberships.scalars())
            if business_ids:
                await teardown.execute(delete(Business).where(Business.id.in_(business_ids)))
            await teardown.execute(delete(User).where(User.id.in_(user_ids)))
        await teardown.execute(delete(Business).where(Business.slug.like("sisli-guzellik%")))


# --- the happy path ---------------------------------------------------------
async def test_registering_creates_user_business_and_owner_membership(
    api: AsyncClient, database: Database
) -> None:
    response = await api.post("/api/v1/auth/register-business", json=_payload())

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["slug"] == "sisli-guzellik-merkezi"

    async with database.session() as check:
        user = await check.scalar(select(User).where(User.email == EMAIL))
        assert user is not None
        assert user.hashed_password is not None
        assert user.is_platform_admin is False

        member = await check.scalar(select(BusinessMember).where(BusinessMember.user_id == user.id))
        assert member is not None
        assert member.role is MemberRole.OWNER
        assert str(member.business_id) == body["business_id"]


async def test_the_new_owner_is_signed_in_and_can_act_immediately(api: AsyncClient) -> None:
    """The session comes back with the registration, so onboarding is one step."""
    response = await api.post("/api/v1/auth/register-business", json=_payload())
    body = response.json()
    token = body["tokens"]["access_token"]

    role = await api.get(f"/api/v1/businesses/{body['slug']}/me", headers=bearer(token))
    roster = await api.get(f"/api/v1/businesses/{body['slug']}/members", headers=bearer(token))

    assert role.json()["role"] == ActingRole.OWNER.value
    assert roster.status_code == 200
    assert len(roster.json()) == 1


async def test_the_password_is_hashed_not_stored(api: AsyncClient, database: Database) -> None:
    await api.post("/api/v1/auth/register-business", json=_payload())

    async with database.session() as check:
        user = await check.scalar(select(User).where(User.email == EMAIL))

    assert user is not None
    assert user.hashed_password is not None
    assert PASSWORD not in user.hashed_password
    assert user.hashed_password.startswith("$argon2")


async def test_the_new_owner_can_sign_in_with_their_password(api: AsyncClient) -> None:
    await api.post("/api/v1/auth/register-business", json=_payload())

    response = await api.post(
        "/api/v1/auth/staff/sign-in", json={"email": EMAIL, "password": PASSWORD}
    )

    assert response.status_code == 200


# --- collisions and rejections ----------------------------------------------
async def test_a_duplicate_email_is_a_conflict(api: AsyncClient) -> None:
    """Deliberately distinguishable, unlike sign-in: a signup form that cannot say
    "you already have an account" is unusable."""
    await api.post("/api/v1/auth/register-business", json=_payload())

    second = await api.post(
        "/api/v1/auth/register-business",
        json=_payload(business_name="Another Salon Entirely"),
    )

    assert second.status_code == 409
    assert second.json()["code"] == "conflict"


async def test_a_duplicate_name_gets_a_distinct_slug(api: AsyncClient, database: Database) -> None:
    first = await api.post("/api/v1/auth/register-business", json=_payload())
    second = await api.post(
        "/api/v1/auth/register-business",
        json=_payload(email="ikinci@yenisalon.example"),
    )

    assert first.status_code == second.status_code == 201
    first_slug = first.json()["slug"]
    second_slug = second.json()["slug"]
    assert first_slug != second_slug
    assert second_slug.startswith("sisli-guzellik-merkezi")

    async with database.session() as check:
        slugs = await check.execute(
            select(Business.slug).where(Business.slug.like("sisli-guzellik%"))
        )
        found = list(slugs.scalars())
    assert len(found) == len(set(found)) == 2


async def test_a_requested_slug_is_honoured_when_free(api: AsyncClient) -> None:
    response = await api.post(
        "/api/v1/auth/register-business", json=_payload(requested_slug="sisli-guzellik-vip")
    )

    assert response.json()["slug"] == "sisli-guzellik-vip"


async def test_a_short_password_is_rejected(api: AsyncClient) -> None:
    """The length rule belongs on *setting* a password, not on checking one."""
    response = await api.post(
        "/api/v1/auth/register-business",
        json=_payload(password="short"),  # noqa: S106 - deliberately too short
    )

    assert response.status_code == 422


async def test_a_malformed_email_is_rejected(api: AsyncClient) -> None:
    response = await api.post("/api/v1/auth/register-business", json=_payload(email="not-an-email"))

    assert response.status_code == 422


async def test_a_failed_registration_leaves_nothing_behind(
    api: AsyncClient, database: Database
) -> None:
    """The transaction is the unit. A rejected attempt must not consume the email.

    Without this, a user whose first attempt failed for any reason would be told
    forever that their own address is taken.
    """
    rejected = await api.post(
        "/api/v1/auth/register-business",
        json=_payload(password="short"),  # noqa: S106 - deliberately too short
    )
    assert rejected.status_code == 422

    async with database.session() as check:
        user = await check.scalar(select(User).where(User.email == EMAIL))
    assert user is None

    retried = await api.post("/api/v1/auth/register-business", json=_payload())
    assert retried.status_code == 201


# --- slug generation, in isolation ------------------------------------------
@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Şişli Güzellik", "sisli-guzellik"),
        # Dotless ı and dotted İ both become plain i: they are visually
        # near-identical, and a slug has to survive being read out over the phone.
        ("Işıl Kuaför", "isil-kuafor"),
        ("İstanbul Berber", "istanbul-berber"),
        ("Çağrı's Barbershop", "cagris-barbershop"),
        ("  Boşluklu   İsim  ", "bosluklu-isim"),
        ("Ünlü Öğretmen Salonu", "unlu-ogretmen-salonu"),
        ("A" * 200, "a" * MAX_SLUG_LENGTH),
        ("!!!", "salon"),
        ("Salon --- İki", "salon-iki"),
        ("🎉🎉🎉", "salon"),
    ],
)
def test_slugify_handles_turkish_and_punctuation(name: str, expected: str) -> None:
    assert slugify(name) == expected


@pytest.mark.parametrize(
    "name",
    ["Şişli Güzellik", "Işıl Kuaför", "!!!", "A" * 200, "🎉🎉🎉", "Salon --- İki"],
)
def test_every_slug_is_url_safe(name: str) -> None:
    """The invariant that actually matters: whatever goes in, the slug is a legal
    path segment and a legal DNS label."""
    result = slugify(name)

    assert re.fullmatch(r"[a-z0-9][a-z0-9-]*", result), result
    assert "--" not in result
    assert not result.endswith("-")
    assert len(result) <= MAX_SLUG_LENGTH
