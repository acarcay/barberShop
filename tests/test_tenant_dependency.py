"""Request-scoped tenant binding.

``get_db`` yields a session with no tenant bound, which under RLS reads as an
empty database. That is fail-closed, so nothing leaks — but it also means a handler
that forgets the binding looks broken rather than dangerous, and the fix has to be
a dependency the handler *takes*, not a step it remembers.

Since authorisation became per-business, the binding comes from the **path**, and
that raises the obvious question: can a caller bind themselves to a tenant by
naming it? They can bind the transaction, yes — and it buys them nothing, because
the same dependency chain resolves their role immediately afterwards and every
protected route refuses. What these tests pin is the mechanical half: the binding
matches the business in the path, it never survives the request, and it never
happens at all for a business that does not exist.

The requests are driven through a real ASGI stack, so the whole chain is covered:
path -> current_business -> set_tenant_context -> RLS.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.database import Database
from app.core.dependencies import SessionDep, TenantSessionDep, current_user
from app.core.principal import Principal
from app.core.tenancy import get_tenant_context
from app.main import create_app
from tests.factories import TenantFixture

pytestmark = pytest.mark.integration


@pytest.fixture
def tenant_app(database: Database) -> FastAPI:
    """An app wired to a real database, with two probe routes."""
    application = create_app()
    application.state.database = database

    @application.get("/_probe/{business_slug}/bound")
    async def bound(session: TenantSessionDep) -> dict[str, str | None]:
        current = await get_tenant_context(session)
        return {"tenant": str(current) if current else None}

    @application.get("/_probe/unbound")
    async def unbound(session: SessionDep) -> dict[str, str | None]:
        current = await get_tenant_context(session)
        return {"tenant": str(current) if current else None}

    return application


@pytest.fixture
async def tenant_client(tenant_app: FastAPI) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=tenant_app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


def _authenticate_as(app: FastAPI, user_id: UUID) -> None:
    """Present a verified identity without minting a real token.

    Only ``current_user`` is overridden. Everything downstream — the business
    lookup, the tenant binding, the role resolution — runs for real.
    """
    app.dependency_overrides[current_user] = lambda: Principal(
        user_id=user_id,
        token_id="test-token",  # noqa: S106 - an id, not a secret
    )


async def test_the_tenant_session_binds_the_business_from_the_path(
    tenant_app: FastAPI, tenant_client: AsyncClient, committed_tenant: TenantFixture
) -> None:
    _authenticate_as(tenant_app, committed_tenant.owner_user.id)

    response = await tenant_client.get(f"/_probe/{committed_tenant.slug}/bound")

    assert response.status_code == 200, response.text
    assert response.json()["tenant"] == str(committed_tenant.id)


async def test_the_plain_session_leaves_the_context_unbound(
    tenant_client: AsyncClient,
) -> None:
    """Which is why tenant endpoints must not use it: they would read nothing."""
    response = await tenant_client.get("/_probe/unbound")

    assert response.status_code == 200
    assert response.json()["tenant"] is None


async def test_an_unauthenticated_request_is_refused_not_silently_unbound(
    tenant_client: AsyncClient, committed_tenant: TenantFixture
) -> None:
    """Without a principal the chain raises rather than binding nothing.

    The distinction matters: an unbound session reads zero rows, which a handler
    could mistake for "this tenant has no data" and report as an empty list instead
    of a 401.
    """
    response = await tenant_client.get(f"/_probe/{committed_tenant.slug}/bound")

    assert response.status_code == 401
    assert response.json()["code"] == "unauthorized"


async def test_a_business_that_does_not_exist_binds_nothing(
    tenant_app: FastAPI, tenant_client: AsyncClient, committed_tenant: TenantFixture
) -> None:
    """The slug is resolved against the database before it is ever bound, so an
    arbitrary path segment cannot become a tenant context."""
    _authenticate_as(tenant_app, committed_tenant.owner_user.id)

    response = await tenant_client.get("/_probe/not-a-real-salon/bound")

    assert response.status_code == 404


async def test_a_deactivated_business_binds_nothing(
    tenant_app: FastAPI,
    tenant_client: AsyncClient,
    committed_tenant: TenantFixture,
    database: Database,
) -> None:
    _authenticate_as(tenant_app, committed_tenant.owner_user.id)

    async with database.session() as setup:
        business = await setup.get(type(committed_tenant.business), committed_tenant.id)
        assert business is not None
        business.is_active = False

    response = await tenant_client.get(f"/_probe/{committed_tenant.slug}/bound")

    assert response.status_code == 404


async def test_the_binding_does_not_survive_the_request(
    tenant_app: FastAPI, tenant_client: AsyncClient, committed_tenant: TenantFixture
) -> None:
    """One request's tenant must not ride the pooled connection into the next."""
    _authenticate_as(tenant_app, committed_tenant.owner_user.id)
    await tenant_client.get(f"/_probe/{committed_tenant.slug}/bound")

    response = await tenant_client.get("/_probe/unbound")

    assert response.json()["tenant"] is None


async def test_each_request_sees_only_its_own_tenant(
    tenant_app: FastAPI,
    tenant_client: AsyncClient,
    committed_tenant: TenantFixture,
    committed_other_tenant: TenantFixture,
) -> None:
    """The same identity, two businesses, two bindings — and no bleed between them."""
    _authenticate_as(tenant_app, committed_tenant.owner_user.id)

    first = await tenant_client.get(f"/_probe/{committed_tenant.slug}/bound")
    second = await tenant_client.get(f"/_probe/{committed_other_tenant.slug}/bound")

    assert first.json()["tenant"] == str(committed_tenant.id)
    assert second.json()["tenant"] == str(committed_other_tenant.id)


async def test_an_unknown_user_still_binds_the_business_it_named(
    tenant_app: FastAPI, tenant_client: AsyncClient, committed_tenant: TenantFixture
) -> None:
    """Documents the boundary honestly rather than implying more than is true.

    A signed token for a user who has no relationship with this salon *does* bind
    the transaction — the binding is not the permission check. What stops them is
    that the role resolves to ``customer`` and every protected route refuses; see
    tests/test_authorization.py.
    """
    _authenticate_as(tenant_app, uuid4())

    response = await tenant_client.get(f"/_probe/{committed_tenant.slug}/bound")

    assert response.status_code == 200
    assert response.json()["tenant"] == str(committed_tenant.id)
