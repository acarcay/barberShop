"""Tenant context propagation to PostgreSQL.

Row Level Security policies read ``app.current_business_id`` from the session.
This module is the only place that writes it.

The variable is set with ``set_config(..., is_local => true)``, which scopes it
to the *transaction* rather than the connection. That matters with a pooled
connection: a value that outlived its transaction would leak into whichever
request borrowed the connection next, which is precisely the bug RLS exists to
prevent.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

TENANT_SETTING: Final = "app.current_business_id"

TENANT_STATE_KEY: Final = "business_id"
"""Attribute on ``request.state`` where authentication publishes the tenant."""

# The third argument is is_local: true == SET LOCAL, so the binding is undone
# when the transaction ends and can never ride a pooled connection into the
# next request. tests/test_tenant_context_pooling.py pins this, and includes a
# control using `false` to prove the test can actually detect a leak.
_SET_TENANT = text("SELECT set_config(:setting, :value, true)")
_GET_TENANT = text("SELECT NULLIF(current_setting(:setting, true), '')")


async def set_tenant_context(session: AsyncSession, business_id: UUID) -> None:
    """Bind ``business_id`` to the current transaction for RLS."""
    await session.execute(_SET_TENANT, {"setting": TENANT_SETTING, "value": str(business_id)})


async def clear_tenant_context(session: AsyncSession) -> None:
    """Unbind the tenant, making every RLS-protected table return no rows."""
    await session.execute(_SET_TENANT, {"setting": TENANT_SETTING, "value": ""})


async def get_tenant_context(session: AsyncSession) -> UUID | None:
    """Return the tenant currently bound to this transaction, if any."""
    result = await session.execute(_GET_TENANT, {"setting": TENANT_SETTING})
    raw = result.scalar_one_or_none()
    return UUID(raw) if raw else None


@asynccontextmanager
async def nested_tenant_context(session: AsyncSession, business_id: UUID) -> AsyncIterator[None]:
    """Switch tenant for a block *within* one transaction, then switch back.

    Only for the rare case of genuinely nested switches — a maintenance job
    that must touch two businesses without committing between them. The normal
    path is one transaction per tenant
    (:meth:`app.core.database.Database.tenant_session`), where the binding ends
    with the transaction and there is nothing to restore.

    Save-and-restore here is not a substitute for transaction scoping; it
    exists because ``SET LOCAL`` unwinds at commit, not at the end of a Python
    ``with`` block.
    """
    previous = await get_tenant_context(session)
    await set_tenant_context(session, business_id)
    try:
        yield
    finally:
        if previous is None:
            await clear_tenant_context(session)
        else:
            await set_tenant_context(session, previous)
