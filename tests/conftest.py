"""Shared fixtures.

The environment is pinned *before* any application module is imported, because
``Settings`` is instantiated (and cached) on first import of ``app.core.config``.
"""

from __future__ import annotations

import os

os.environ.setdefault("ENVIRONMENT", "test")
# At least 32 bytes: PyJWT warns below the HS256 recommended key length.
os.environ.setdefault("SECRET_KEY", "test-only-secret-key-padded-to-thirty-two-plus")
os.environ.setdefault("LOG_LEVEL", "WARNING")

import asyncio
from collections.abc import AsyncIterator, Iterator

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.core.config import Settings, get_settings
from app.core.database import Database
from app.core.dependencies import (
    get_cache,
    get_database,
    get_health_service,
    get_notification_sender,
)
from app.main import create_app
from app.models import Business, User
from app.services.health import HealthService
from tests.factories import STAFF_PASSWORD, TenantFixture, create_tenant
from tests.fakes import FakeCache, RecordingNotificationSender


class FakeProbe:
    """Stands in for any :class:`~app.integrations.protocols.Pingable`."""

    def __init__(self, *, fails: bool = False, hangs: bool = False) -> None:
        self.fails = fails
        self.hangs = hangs
        self.calls = 0

    async def ping(self) -> None:
        """Succeed, fail or hang, depending on how the fake was built."""
        self.calls += 1
        if self.hangs:
            await asyncio.sleep(60)
        if self.fails:
            msg = "connection refused to postgres://user:hunter2@db:5432"
            raise ConnectionError(msg)


@pytest.fixture(scope="session")
def settings() -> Settings:
    """Settings as loaded from the test environment."""
    return get_settings()


@pytest.fixture
def app() -> Iterator[FastAPI]:
    """A fresh application with no real database or cache attached."""
    application = create_app()
    yield application
    application.dependency_overrides.clear()


@pytest.fixture
def healthy_probes(app: FastAPI) -> tuple[FakeProbe, FakeProbe]:
    """Override the health service with probes that succeed."""
    database, cache = FakeProbe(), FakeProbe()
    app.dependency_overrides[get_health_service] = lambda: HealthService(
        database=database, cache=cache
    )
    return database, cache


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    """Client that surfaces the app's own error responses."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        yield async_client


async def _open_or_skip(dsn: str, label: str) -> Database:
    """Build a Database, skipping the test when the DSN cannot be reached."""
    instance = Database(dsn)
    try:
        async with instance.session() as probe:
            await probe.execute(text("SELECT 1"))
    except (SQLAlchemyError, OSError) as exc:
        # asyncpg surfaces a bare OSError when nothing is listening at all.
        await instance.dispose()
        pytest.skip(f"{label} is not reachable: {type(exc).__name__}")
    return instance


@pytest.fixture
async def database(settings: Settings) -> AsyncIterator[Database]:
    """A live database on the *owner* connection, or a skip.

    Fixtures build data across several tenants, which the application role
    cannot do by design — RLS confines it to one business at a time. Test setup
    is therefore an owner operation, exactly like migrations and seeding.
    Isolation itself is exercised against the real application credentials by
    the ``app_database`` fixture below.

    Keeps ``make test`` usable on a laptop with the stack down while still
    running for real in CI, where the service container is always present.
    """
    instance = await _open_or_skip(settings.migration_dsn, "PostgreSQL")
    yield instance
    await instance.dispose()


@pytest.fixture
async def app_database(settings: Settings) -> AsyncIterator[Database]:
    """A live database on the credentials the application actually uses.

    Skips rather than fails when the role has no LOGIN yet — that is the state
    of a checkout whose migrations have not been run.
    """
    instance = await _open_or_skip(settings.database_dsn, "The application role")
    yield instance
    await instance.dispose()


@pytest.fixture
async def connection(database: Database) -> AsyncIterator[AsyncConnection]:
    """An open connection inside a transaction that is always rolled back."""
    async with database.engine.connect() as conn:
        transaction = await conn.begin()
        try:
            yield conn
        finally:
            await transaction.rollback()


@pytest.fixture
async def session(connection: AsyncConnection) -> AsyncIterator[AsyncSession]:
    """A session bound to the rolled-back transaction.

    ``join_transaction_mode="create_savepoint"`` turns any ``commit()`` inside
    the test into a savepoint release, so code under test can commit normally
    while the outer transaction still discards everything afterwards.
    """
    async with AsyncSession(
        bind=connection,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    ) as async_session:
        yield async_session


@pytest.fixture
async def tenant(session: AsyncSession) -> TenantFixture:
    """A populated business to act as the tenant under test."""
    return await create_tenant(session, name="Alpha Salon")


@pytest.fixture
async def other_tenant(session: AsyncSession) -> TenantFixture:
    """A second business, used to prove isolation."""
    return await create_tenant(session, name="Beta Salon")


@pytest.fixture
def cache() -> FakeCache:
    """An in-memory cache with steppable expiry."""
    return FakeCache()


@pytest.fixture
def notifications() -> RecordingNotificationSender:
    """A notification sender that records instead of sending."""
    return RecordingNotificationSender()


@pytest.fixture
async def api(
    database: Database,
    cache: FakeCache,
    notifications: RecordingNotificationSender,
) -> AsyncIterator[AsyncClient]:
    """A real app against a real database; only Redis and messaging are faked.

    Distinct from the ``client`` fixture, which has no database at all. Auth opens
    its own transaction per request, so tests using this one cannot rely on the
    rolled-back ``session`` fixture — they build their data with
    :func:`committed_tenant` and clean up after themselves.
    """
    app: FastAPI = create_app()
    app.state.database = database
    app.dependency_overrides[get_database] = lambda: database
    app.dependency_overrides[get_cache] = lambda: cache
    app.dependency_overrides[get_notification_sender] = lambda: notifications

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as http:
        yield http
    app.dependency_overrides.clear()


@pytest.fixture
async def committed_tenant(database: Database) -> AsyncIterator[TenantFixture]:
    """A tenant visible to other connections, removed afterwards.

    Deleting the business cascades through every tenant-scoped table, but ``users``
    is global and survives — and its unique email would collide on the next run, so
    the staff identities are removed explicitly.
    """
    async with database.session() as setup:
        tenant = await create_tenant(setup, name="Alpha Salon")
        business_id = tenant.business.id
        user_ids = [tenant.owner_user.id, tenant.staff_user.id]

    try:
        yield tenant
    finally:
        async with database.session() as teardown:
            await teardown.execute(delete(Business).where(Business.id == business_id))
            await teardown.execute(delete(User).where(User.id.in_(user_ids)))


@pytest.fixture
async def committed_other_tenant(database: Database) -> AsyncIterator[TenantFixture]:
    """A second committed tenant, for proving cross-business refusals."""
    async with database.session() as setup:
        tenant = await create_tenant(setup, name="Beta Salon")
        business_id = tenant.business.id
        user_ids = [tenant.owner_user.id, tenant.staff_user.id]

    try:
        yield tenant
    finally:
        async with database.session() as teardown:
            await teardown.execute(delete(Business).where(Business.id == business_id))
            await teardown.execute(delete(User).where(User.id.in_(user_ids)))


async def sign_in(api: AsyncClient, email: str, password: str = STAFF_PASSWORD) -> str:
    """Sign in and return the access token."""
    response = await api.post(
        "/api/v1/auth/staff/sign-in", json={"email": email, "password": password}
    )
    assert response.status_code == 200, response.text
    token: str = response.json()["access_token"]
    return token


def bearer(token: str) -> dict[str, str]:
    """Authorization header for ``token``."""
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def tolerant_client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    """Client that does not re-raise unhandled server exceptions.

    Starlette's ``ServerErrorMiddleware`` re-raises after the 500 response is
    sent so the error reaches the server logs; this client lets a test assert
    on that response instead of catching the exception.
    """
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        yield async_client
