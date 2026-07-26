"""Isolation holds on the connection the application actually opens.

Every other RLS test reaches the unprivileged role with ``SET LOCAL ROLE`` on
an owner connection. That proves the *policies* work, but not that the
*deployment* uses them: if DATABASE_URL pointed at the owner, those tests would
still pass while production ran with isolation silently disabled.

So these tests log in with the real application credentials. Data is committed
first, because a second connection cannot see another's open transaction —
which means these are the only tests here that clean up after themselves.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import Database
from app.core.db_role import UnsafeDatabaseRoleError, assert_least_privilege, inspect_role
from app.core.tenancy import set_tenant_context
from app.models import TENANT_SCOPED_TABLES, Business, Customer, User
from tests.factories import TenantFixture, create_tenant

pytestmark = pytest.mark.integration


@pytest.fixture
async def committed_tenants(
    database: Database,
) -> AsyncIterator[tuple[TenantFixture, TenantFixture]]:
    """Two businesses visible to other connections, removed afterwards."""
    async with database.session() as setup:
        first = await create_tenant(setup, name="Committed Alpha")
        second = await create_tenant(setup, name="Committed Beta")
        identifiers = (first.business.id, second.business.id)
        staff_ids = [
            member.user_id
            for tenant in (first, second)
            for member in (tenant.member, tenant.second_member)
        ]

    try:
        yield first, second
    finally:
        async with database.session() as teardown:
            await teardown.execute(delete(Business).where(Business.id.in_(identifiers)))
            await teardown.execute(delete(User).where(User.id.in_(staff_ids)))


async def _customer_business_ids(session: AsyncSession) -> set[object]:
    result = await session.execute(select(Customer.business_id))
    return set(result.scalars().all())


async def test_the_application_role_is_not_a_superuser_and_owns_nothing(
    app_database: Database,
) -> None:
    """The precondition every policy depends on."""
    async with app_database.session() as session:
        privileges = await inspect_role(session, TENANT_SCOPED_TABLES)

    assert not privileges.is_superuser
    assert not privileges.owns_tenant_tables
    assert not privileges.bypasses_rls


async def test_isolation_holds_on_the_real_connection(
    app_database: Database, committed_tenants: tuple[TenantFixture, TenantFixture]
) -> None:
    alpha, beta = committed_tenants

    async with app_database.session() as session:
        await set_tenant_context(session, alpha.id)
        visible = await _customer_business_ids(session)

    assert alpha.id in visible
    assert beta.id not in visible


async def test_the_real_connection_sees_nothing_without_a_tenant(
    app_database: Database, committed_tenants: tuple[TenantFixture, TenantFixture]
) -> None:
    async with app_database.session() as session:
        total = await session.execute(select(func.count()).select_from(Customer))

    assert total.scalar_one() == 0


async def test_the_real_connection_cannot_write_into_another_tenant(
    app_database: Database, committed_tenants: tuple[TenantFixture, TenantFixture]
) -> None:
    alpha, beta = committed_tenants

    async def smuggle() -> None:
        async with app_database.session() as session:
            await set_tenant_context(session, alpha.id)
            session.add(
                Customer(business_id=beta.id, full_name="Smuggled", phone_e164="+905339999123")
            )
            await session.flush()

    with pytest.raises(ProgrammingError, match="row-level security"):
        await smuggle()


async def test_the_application_role_cannot_read_migration_bookkeeping(
    app_database: Database,
) -> None:
    """alembic_version is the owner's business, not the application's.

    Also the reason the initial downgrade failed: a stray ACL there blocked
    DROP ROLE. Keeping the separation deliberate keeps that fixed.
    """
    async with app_database.session() as session:
        with pytest.raises(ProgrammingError, match="permission denied"):
            await session.execute(text("SELECT * FROM alembic_version"))


async def test_the_startup_guard_accepts_the_application_role(
    app_database: Database,
) -> None:
    async with app_database.session() as session:
        privileges = await assert_least_privilege(session, TENANT_SCOPED_TABLES)

    assert privileges.role_name


async def test_the_startup_guard_refuses_the_owner_role(database: Database) -> None:
    """A deployment pointed at the migration credentials must not boot."""
    async with database.session() as session:
        with pytest.raises(UnsafeDatabaseRoleError, match="Row Level Security"):
            await assert_least_privilege(session, TENANT_SCOPED_TABLES)
