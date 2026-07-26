"""Per-business authorisation: role resolution and cross-tenant refusals.

The two properties this file exists for:

**One identity, different roles.** The same session, presented at two businesses,
resolves to two different roles. That is the whole reason the token carries no
business.

**Outside the tenant means 404, not 403.** A staff member of Alpha touching Beta's
resources must not learn that they exist. Inside a business, an under-privileged
member gets 403 — hiding their own workplace from them would be noise, not
security. The line is membership, not role rank.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import delete

from app.core.database import Database
from app.core.security import hash_password
from app.models import ActingRole, BusinessMember, Customer, MemberRole, User
from tests.conftest import bearer, sign_in
from tests.factories import STAFF_PASSWORD, TenantFixture

pytestmark = pytest.mark.integration


def _members_url(slug: str) -> str:
    return f"/api/v1/businesses/{slug}/members"


def _me_url(slug: str) -> str:
    return f"/api/v1/businesses/{slug}/me"


# --- role resolution --------------------------------------------------------
async def test_the_owner_resolves_as_owner_at_their_own_salon(
    api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    token = await sign_in(api, committed_tenant.owner_email)

    response = await api.get(_me_url(committed_tenant.slug), headers=bearer(token))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["role"] == ActingRole.OWNER.value
    assert body["business_id"] == str(committed_tenant.id)
    assert body["member_id"] == str(committed_tenant.member.id)


async def test_one_session_resolves_to_a_different_role_at_each_business(
    api: AsyncClient,
    committed_tenant: TenantFixture,
    committed_other_tenant: TenantFixture,
    database: Database,
) -> None:
    """Owner of Alpha, customer of Beta — the case the whole design exists for.

    Note there is no second sign-in: the *same* access token is presented at both
    businesses and answers differently, because the role is read per request rather
    than signed into the token.
    """
    async with database.session() as setup:
        # The Alpha owner has booked at Beta before, so Beta has a customer row
        # for them. Written on the owner connection, which spans both tenants.
        setup.add(
            Customer(
                business_id=committed_other_tenant.id,
                user_id=committed_tenant.owner_user.id,
                full_name="Alpha's owner, as a Beta customer",
                phone_e164="+905000000042",
            )
        )

    token = await sign_in(api, committed_tenant.owner_email)

    at_alpha = await api.get(_me_url(committed_tenant.slug), headers=bearer(token))
    at_beta = await api.get(_me_url(committed_other_tenant.slug), headers=bearer(token))

    assert at_alpha.json()["role"] == ActingRole.OWNER.value
    assert at_beta.json()["role"] == ActingRole.CUSTOMER.value
    assert at_beta.json()["customer_id"] is not None
    assert at_alpha.json()["user_id"] == at_beta.json()["user_id"]


async def test_a_stranger_resolves_as_a_customer(
    api: AsyncClient, committed_tenant: TenantFixture, committed_other_tenant: TenantFixture
) -> None:
    """Being a customer is the default relationship with a public booking page.

    Requiring an existing ``customers`` row would mean nobody could make a first
    booking.
    """
    token = await sign_in(api, committed_tenant.owner_email)

    response = await api.get(_me_url(committed_other_tenant.slug), headers=bearer(token))

    assert response.status_code == 200
    assert response.json()["role"] == ActingRole.CUSTOMER.value
    assert response.json()["customer_id"] is None
    assert response.json()["member_id"] is None


async def test_a_demotion_takes_effect_on_the_next_request(
    api: AsyncClient, committed_tenant: TenantFixture, database: Database
) -> None:
    """The role is not in the token, so it does not survive being changed.

    With a signed role claim this would take until the token expired.
    """
    token = await sign_in(api, committed_tenant.owner_email)
    assert (
        await api.get(_members_url(committed_tenant.slug), headers=bearer(token))
    ).status_code == 200

    async with database.session() as setup:
        member = await setup.get(BusinessMember, committed_tenant.member.id)
        assert member is not None
        member.role = MemberRole.STAFF

    after = await api.get(_members_url(committed_tenant.slug), headers=bearer(token))

    assert after.status_code == 403


async def test_removing_a_membership_takes_effect_immediately(
    api: AsyncClient, committed_tenant: TenantFixture, database: Database
) -> None:
    """A fired employee stops being staff on their next request, not at token expiry."""
    token = await sign_in(api, committed_tenant.staff_email)

    async with database.session() as setup:
        await setup.execute(
            delete(BusinessMember).where(BusinessMember.id == committed_tenant.second_member.id)
        )

    response = await api.get(_me_url(committed_tenant.slug), headers=bearer(token))

    assert response.json()["role"] == ActingRole.CUSTOMER.value


# --- 404 versus 403 ---------------------------------------------------------
async def test_staff_of_one_business_get_404_not_403_at_another(
    api: AsyncClient, committed_tenant: TenantFixture, committed_other_tenant: TenantFixture
) -> None:
    """The headline rule. A 403 would confirm that Beta's roster exists."""
    token = await sign_in(api, committed_tenant.owner_email)

    response = await api.get(_members_url(committed_other_tenant.slug), headers=bearer(token))

    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


async def test_the_404_is_identical_to_one_for_a_business_that_does_not_exist(
    api: AsyncClient, committed_tenant: TenantFixture, committed_other_tenant: TenantFixture
) -> None:
    """Otherwise the pair of responses is itself the disclosure.

    Distinguishable bodies would let a caller enumerate which slugs are real by
    comparing the two.
    """
    token = await sign_in(api, committed_tenant.owner_email)

    real = await api.get(_members_url(committed_other_tenant.slug), headers=bearer(token))
    imaginary = await api.get(_members_url("no-such-salon-at-all"), headers=bearer(token))

    assert real.status_code == imaginary.status_code == 404
    assert real.json()["detail"] == imaginary.json()["detail"]


async def test_an_under_privileged_member_gets_403_inside_their_own_business(
    api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    """The control for the 404 rule.

    Without this, "everything is 404" would satisfy the test above while telling us
    nothing about whether the distinction works.
    """
    token = await sign_in(api, committed_tenant.staff_email)

    response = await api.get(_members_url(committed_tenant.slug), headers=bearer(token))

    assert response.status_code == 403
    assert response.json()["code"] == "forbidden"


async def test_a_deactivated_business_is_a_404_even_for_its_owner(
    api: AsyncClient, committed_tenant: TenantFixture, database: Database
) -> None:
    token = await sign_in(api, committed_tenant.owner_email)

    async with database.session() as setup:
        business = await setup.get(type(committed_tenant.business), committed_tenant.id)
        assert business is not None
        business.is_active = False

    response = await api.get(_me_url(committed_tenant.slug), headers=bearer(token))

    assert response.status_code == 404


async def test_an_unauthenticated_request_is_401_before_any_business_lookup(
    api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    """Missing credentials is not the same failure as being refused."""
    response = await api.get(_members_url(committed_tenant.slug))

    assert response.status_code == 401


# --- self-or-role -----------------------------------------------------------
async def test_a_member_may_update_their_own_row(
    api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    token = await sign_in(api, committed_tenant.staff_email)

    response = await api.patch(
        f"{_members_url(committed_tenant.slug)}/{committed_tenant.second_member.id}",
        headers=bearer(token),
        json={"is_bookable": False},
    )

    assert response.status_code == 200, response.text
    assert response.json()["is_bookable"] is False


async def test_a_member_may_not_update_someone_elses_row(
    api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    """Staff may edit their own schedule and nobody else's."""
    token = await sign_in(api, committed_tenant.staff_email)

    response = await api.patch(
        f"{_members_url(committed_tenant.slug)}/{committed_tenant.member.id}",
        headers=bearer(token),
        json={"is_bookable": False},
    )

    assert response.status_code == 403


async def test_a_manager_may_update_anyone(
    api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    token = await sign_in(api, committed_tenant.owner_email)

    response = await api.patch(
        f"{_members_url(committed_tenant.slug)}/{committed_tenant.second_member.id}",
        headers=bearer(token),
        json={"display_order": 7},
    )

    assert response.status_code == 200
    assert response.json()["display_order"] == 7


async def test_a_member_id_from_another_business_is_a_404(
    api: AsyncClient, committed_tenant: TenantFixture, committed_other_tenant: TenantFixture
) -> None:
    """Addressed under Alpha's slug with Beta's member id.

    The tenant-scoped repository cannot see it, so the answer is "no such member"
    rather than a cross-tenant write.
    """
    token = await sign_in(api, committed_tenant.owner_email)

    response = await api.patch(
        f"{_members_url(committed_tenant.slug)}/{committed_other_tenant.member.id}",
        headers=bearer(token),
        json={"is_bookable": False},
    )

    assert response.status_code == 404


async def test_the_roster_only_ever_contains_one_businesss_members(
    api: AsyncClient, committed_tenant: TenantFixture, committed_other_tenant: TenantFixture
) -> None:
    token = await sign_in(api, committed_tenant.owner_email)

    response = await api.get(_members_url(committed_tenant.slug), headers=bearer(token))

    ids = {member["id"] for member in response.json()}
    assert ids == {str(committed_tenant.member.id), str(committed_tenant.second_member.id)}
    assert str(committed_other_tenant.member.id) not in ids


# --- platform admin ---------------------------------------------------------
async def test_a_platform_admin_acts_at_a_business_with_no_membership(
    api: AsyncClient, committed_tenant: TenantFixture, database: Database
) -> None:
    """The only role that works without a ``business_members`` row — which is the
    entire reason it is a column on ``users`` rather than a fourth member role."""
    async with database.session() as setup:
        admin = User(
            full_name="Support",
            email="support@berber.example",
            hashed_password=hash_password(STAFF_PASSWORD),
            is_active=True,
            is_platform_admin=True,
        )
        setup.add(admin)
        await setup.flush()
        admin_id = admin.id

    try:
        token = await sign_in(api, "support@berber.example")

        role = await api.get(_me_url(committed_tenant.slug), headers=bearer(token))
        roster = await api.get(_members_url(committed_tenant.slug), headers=bearer(token))

        assert role.json()["role"] == ActingRole.PLATFORM_ADMIN.value
        assert role.json()["member_id"] is None
        assert roster.status_code == 200
    finally:
        async with database.session() as teardown:
            await teardown.execute(delete(User).where(User.id == admin_id))


async def test_the_platform_admin_flag_cannot_be_self_granted(
    api: AsyncClient, committed_tenant: TenantFixture
) -> None:
    """It is a signed claim, so forging it needs the secret. A normal sign-in
    never produces it."""
    token = await sign_in(api, committed_tenant.owner_email)

    me = await api.get("/api/v1/auth/me", headers=bearer(token))

    assert me.json()["is_platform_admin"] is False
