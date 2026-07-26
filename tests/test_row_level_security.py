"""Row Level Security: the layer that holds when the application forgets.

These tests run as ``berber_app`` — the unprivileged role the application is
meant to connect as. That detail is the whole test: PostgreSQL exempts
superusers and table owners from RLS, so running them as the migration role
would prove nothing. One test below pins that exemption explicitly, because it
is the failure mode most likely to give a false sense of safety in production.
"""

from __future__ import annotations

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tenancy import clear_tenant_context, nested_tenant_context, set_tenant_context
from app.models import TENANT_SCOPED_TABLES, Appointment, Customer
from tests.factories import TenantFixture, make_appointment
from tests.test_exclusion_constraint import BASE_START

pytestmark = pytest.mark.integration

APP_ROLE = "berber_app"


async def _become_application_role(session: AsyncSession) -> None:
    """Drop from the owning role to the one the application uses.

    ``SET LOCAL`` scopes the change to this transaction, which the fixture
    rolls back.
    """
    await session.execute(text(f"SET LOCAL ROLE {APP_ROLE}"))


async def _count(session: AsyncSession, model: type[Customer] | type[Appointment]) -> int:
    result = await session.execute(select(func.count()).select_from(model))
    return int(result.scalar_one())


async def test_reads_are_confined_to_the_bound_tenant(
    session: AsyncSession, tenant: TenantFixture, other_tenant: TenantFixture
) -> None:
    session.add(make_appointment(tenant, starts_at=BASE_START))
    session.add(make_appointment(other_tenant, starts_at=BASE_START))
    await session.flush()

    await _become_application_role(session)
    await set_tenant_context(session, tenant.id)

    customers = (await session.execute(select(Customer))).scalars().all()
    appointments = (await session.execute(select(Appointment))).scalars().all()

    assert {customer.business_id for customer in customers} == {tenant.id}
    assert {booking.business_id for booking in appointments} == {tenant.id}


async def test_the_other_tenants_rows_are_invisible_not_merely_filtered(
    session: AsyncSession, tenant: TenantFixture, other_tenant: TenantFixture
) -> None:
    """Even a direct lookup by primary key returns nothing across the boundary."""
    await session.flush()
    target_id = other_tenant.customer.id

    await _become_application_role(session)
    await set_tenant_context(session, tenant.id)

    found = await session.execute(select(Customer).where(Customer.id == target_id))

    assert found.scalar_one_or_none() is None


async def test_an_unset_tenant_context_fails_closed(
    session: AsyncSession, tenant: TenantFixture
) -> None:
    """No context means no rows — never "all rows"."""
    await session.flush()

    await _become_application_role(session)
    await clear_tenant_context(session)

    assert await _count(session, Customer) == 0


async def test_writing_into_another_tenant_is_rejected(
    session: AsyncSession, tenant: TenantFixture, other_tenant: TenantFixture
) -> None:
    """The policy's WITH CHECK clause covers inserts, not just reads."""
    await session.flush()

    await _become_application_role(session)
    await set_tenant_context(session, tenant.id)

    smuggled = Customer(
        business_id=other_tenant.id,
        full_name="Smuggled",
        phone_e164="+905339999999",
    )
    session.add(smuggled)

    with pytest.raises(ProgrammingError, match="row-level security"):
        await session.flush()


async def test_moving_a_row_to_another_tenant_is_rejected(
    session: AsyncSession, tenant: TenantFixture, other_tenant: TenantFixture
) -> None:
    await session.flush()
    customer_id = tenant.customer.id

    await _become_application_role(session)
    await set_tenant_context(session, tenant.id)

    statement = (
        update(Customer).where(Customer.id == customer_id).values(business_id=other_tenant.id)
    )

    with pytest.raises(ProgrammingError, match="row-level security"):
        await session.execute(statement)


async def test_the_nested_helper_restores_the_previous_tenant(
    session: AsyncSession, tenant: TenantFixture, other_tenant: TenantFixture
) -> None:
    """Save-and-restore is for switches *inside* one transaction only.

    SET LOCAL unwinds at commit, not at the end of a Python block, so a nested
    switch does need restoring. The normal path never nests: one transaction
    per tenant, via Database.tenant_session.
    """
    await session.flush()

    await _become_application_role(session)
    await set_tenant_context(session, tenant.id)

    async with nested_tenant_context(session, other_tenant.id):
        assert {c.business_id for c in (await session.execute(select(Customer))).scalars()} == {
            other_tenant.id
        }

    assert {c.business_id for c in (await session.execute(select(Customer))).scalars()} == {
        tenant.id
    }


async def test_every_tenant_scoped_table_has_a_policy(session: AsyncSession) -> None:
    """Catches a new tenant table shipped without an RLS policy."""
    result = await session.execute(
        text(
            "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND c.relrowsecurity AND c.relforcerowsecurity"
        )
    )
    protected = {row[0] for row in result}

    assert set(TENANT_SCOPED_TABLES) <= protected


async def test_a_superuser_bypasses_rls(
    session: AsyncSession, tenant: TenantFixture, other_tenant: TenantFixture
) -> None:
    """Documents why the application must not connect as the migration role.

    PostgreSQL exempts superusers and BYPASSRLS roles from every policy. The
    isolation above is real only for a role like ``berber_app``; connecting the
    application as the owner would silently disable the entire second layer.
    """
    await session.flush()
    await set_tenant_context(session, tenant.id)  # still the owning role

    visible = {
        customer.business_id for customer in (await session.execute(select(Customer))).scalars()
    }

    assert {tenant.id, other_tenant.id} <= visible
