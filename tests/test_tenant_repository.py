"""Every statement the tenant repository emits must be tenant-scoped.

Rather than reading the class and trusting it, these tests hook SQLAlchemy's
cursor-execute event and inspect the SQL that actually reaches PostgreSQL. A
method added later that forgets the predicate fails here, which is the point:
the guarantee is checked, not documented.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import Database
from app.core.exceptions import ForbiddenError
from app.models import Customer
from app.repositories.tenant import TenantRepository
from tests.factories import TenantFixture

pytestmark = pytest.mark.integration


class CustomerRepository(TenantRepository[Customer]):
    """Concrete repository under test."""

    model = Customer


@pytest.fixture
def captured_sql(database: Database) -> Iterator[list[str]]:
    """Record every statement sent over this engine's connections."""
    statements: list[str] = []

    def record(
        conn: Any,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        statements.append(" ".join(statement.split()))

    event.listen(database.engine.sync_engine, "before_cursor_execute", record)
    yield statements
    event.remove(database.engine.sync_engine, "before_cursor_execute", record)


def _touching_customers(statements: list[str]) -> list[str]:
    return [statement for statement in statements if "customers" in statement.lower()]


_TENANT_PREDICATE = re.compile(r"business_id\s*(=|in\b)", re.IGNORECASE)


def is_tenant_scoped(statement: str) -> bool:
    """Whether ``statement`` genuinely constrains the tenant.

    Merely mentioning ``business_id`` is not enough — every ``SELECT *`` lists
    the column. For anything with a WHERE clause the predicate must appear
    *inside* that clause; an INSERT has no WHERE, so the requirement is that it
    supplies the column at all (the NOT NULL constraint does the rest).
    """
    verb = statement.split(maxsplit=1)[0].upper()
    if verb == "INSERT":
        return "business_id" in statement.lower()

    _, separator, where_clause = statement.lower().partition(" where ")
    if not separator:
        return False
    return bool(_TENANT_PREDICATE.search(where_clause))


async def test_every_emitted_statement_carries_the_tenant_predicate(
    session: AsyncSession, tenant: TenantFixture, captured_sql: list[str]
) -> None:
    repository = CustomerRepository(session, tenant.id)
    captured_sql.clear()  # discard the fixture's own inserts

    await repository.get(tenant.customer.id)
    await repository.list()
    await repository.count()
    await repository.exists()
    created = await repository.add(
        Customer(full_name="New", phone_e164=f"+9053{uuid4().int % 10**8:08d}")
    )
    await repository.delete(created)
    await repository.delete_by_id(uuid4())

    touched = _touching_customers(captured_sql)
    assert touched, "expected the repository to emit SQL against customers"

    offenders = [statement for statement in touched if not is_tenant_scoped(statement)]
    assert not offenders, "statements without a business_id predicate:\n" + "\n".join(offenders)


async def test_the_check_would_catch_an_unscoped_query(
    session: AsyncSession, tenant: TenantFixture, captured_sql: list[str]
) -> None:
    """Guards the guard: an unfiltered SELECT must fail the assertion above."""
    captured_sql.clear()

    await session.execute(select(Customer))

    touched = _touching_customers(captured_sql)
    assert touched
    # The column is listed in the SELECT, but nothing constrains it.
    assert all("business_id" in statement for statement in touched)
    assert not any(is_tenant_scoped(statement) for statement in touched)


async def test_reads_cannot_reach_another_tenants_row(
    session: AsyncSession, tenant: TenantFixture, other_tenant: TenantFixture
) -> None:
    repository = CustomerRepository(session, tenant.id)

    assert await repository.get(other_tenant.customer.id) is None
    assert await repository.count() == 1


async def test_add_stamps_the_tenant_automatically(
    session: AsyncSession, tenant: TenantFixture
) -> None:
    repository = CustomerRepository(session, tenant.id)

    created = await repository.add(Customer(full_name="Auto", phone_e164="+905330000001"))

    assert created.business_id == tenant.id


async def test_add_refuses_a_row_belonging_to_another_tenant(
    session: AsyncSession, tenant: TenantFixture, other_tenant: TenantFixture
) -> None:
    repository = CustomerRepository(session, tenant.id)
    foreign = Customer(business_id=other_tenant.id, full_name="Foreign", phone_e164="+905330000002")

    with pytest.raises(ForbiddenError):
        await repository.add(foreign)


async def test_delete_refuses_another_tenants_row(
    session: AsyncSession, tenant: TenantFixture, other_tenant: TenantFixture
) -> None:
    repository = CustomerRepository(session, tenant.id)

    with pytest.raises(ForbiddenError):
        await repository.delete(other_tenant.customer)


async def test_delete_by_id_is_a_no_op_across_tenants(
    session: AsyncSession, tenant: TenantFixture, other_tenant: TenantFixture
) -> None:
    repository = CustomerRepository(session, tenant.id)

    removed = await repository.delete_by_id(other_tenant.customer.id)

    assert removed == 0
    assert await CustomerRepository(session, other_tenant.id).count() == 1
