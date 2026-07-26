"""The tenant context must not outlive its transaction.

With a connection pool, a session-scoped ``SET`` would leave the previous
request's tenant bound to the connection, and the next request to borrow it
would read another business's rows. No test that holds its own connection can
see that, so these tests force reuse: the engine is built with exactly one
connection and no overflow, which makes the second session provably the same
physical connection as the first.

``test_a_session_scoped_setting_does_leak`` is the control. It performs the
identical sequence with ``is_local => false`` and asserts the value *survives*.
Without it, the test above could pass for the wrong reason — a pool that
silently opened a second connection would look identical to correct behaviour.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.database import Database
from app.core.tenancy import TENANT_SETTING, get_tenant_context, set_tenant_context

pytestmark = pytest.mark.integration


@pytest.fixture
async def single_connection_database(settings: Settings) -> AsyncIterator[Database]:
    """An engine with exactly one connection, so reuse is guaranteed."""
    instance = Database(
        settings.migration_dsn,
        pool_size=1,
        max_overflow=0,
    )
    yield instance
    await instance.dispose()


async def _connection_identity(session: AsyncSession) -> int:
    """Backend PID — proves whether two sessions share a physical connection."""
    result = await session.execute(text("SELECT pg_backend_pid()"))
    return int(result.scalar_one())


async def test_the_pool_really_does_hand_back_the_same_connection(
    single_connection_database: Database,
) -> None:
    """Establishes the premise the leak tests depend on."""
    async with single_connection_database.session() as first:
        first_pid = await _connection_identity(first)
    async with single_connection_database.session() as second:
        second_pid = await _connection_identity(second)

    assert first_pid == second_pid


async def test_tenant_context_does_not_survive_the_transaction(
    single_connection_database: Database,
) -> None:
    business_id = uuid4()

    async with single_connection_database.session() as first:
        await set_tenant_context(first, business_id)
        assert await get_tenant_context(first) == business_id

    # Same connection, new transaction.
    async with single_connection_database.session() as second:
        assert await get_tenant_context(second) is None


async def test_tenant_session_binds_and_releases_in_one_step(
    single_connection_database: Database,
) -> None:
    """The worker-facing helper: one transaction, one tenant, nothing to unwind."""
    business_id = uuid4()

    async with single_connection_database.tenant_session(business_id) as session:
        assert await get_tenant_context(session) == business_id

    async with single_connection_database.session() as session:
        assert await get_tenant_context(session) is None


async def test_a_session_scoped_setting_does_leak(
    single_connection_database: Database,
) -> None:
    """The control: proves the test above can actually detect a leak.

    ``is_local => false`` is what a plain ``SET`` compiles to. If this test ever
    stops leaking, the detection mechanism above has broken and its passing
    means nothing.
    """
    leaked_value = str(uuid4())

    async with single_connection_database.session() as first:
        await first.execute(
            text("SELECT set_config(:setting, :value, false)"),
            {"setting": TENANT_SETTING, "value": leaked_value},
        )

    async with single_connection_database.session() as second:
        result = await second.execute(
            text("SELECT current_setting(:setting, true)"), {"setting": TENANT_SETTING}
        )
        assert result.scalar_one() == leaked_value

        # Leave the connection clean for whoever borrows it next.
        await second.execute(
            text("SELECT set_config(:setting, '', false)"), {"setting": TENANT_SETTING}
        )
