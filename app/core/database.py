"""Async engine, sessionmaker and unit-of-work.

The :class:`Database` object owns the engine and the sessionmaker, and exposes
exactly one way to obtain a session — :meth:`Database.session` — so the
commit / rollback / close policy lives in a single place and is shared by the
HTTP layer and background workers alike.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Self
from uuid import UUID

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import Settings
from app.core.logging import get_logger
from app.core.tenancy import set_tenant_context

logger = get_logger("app.db")


class Database:
    """Owns the async engine and hands out sessions with unit-of-work semantics."""

    def __init__(
        self,
        dsn: str,
        *,
        echo: bool = False,
        pool_size: int = 5,
        max_overflow: int = 10,
        pool_recycle_seconds: int = 1800,
    ) -> None:
        self._engine: AsyncEngine = create_async_engine(
            dsn,
            echo=echo,
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_recycle=pool_recycle_seconds,
            pool_pre_ping=True,
        )
        self._sessionmaker: async_sessionmaker[AsyncSession] = async_sessionmaker(
            bind=self._engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        """Build a :class:`Database` from application settings."""
        return cls(
            settings.database_dsn,
            echo=settings.DB_ECHO,
            pool_size=settings.DB_POOL_SIZE,
            max_overflow=settings.DB_MAX_OVERFLOW,
            pool_recycle_seconds=settings.DB_POOL_RECYCLE_SECONDS,
        )

    @property
    def engine(self) -> AsyncEngine:
        """The underlying async engine (needed by migrations and diagnostics)."""
        return self._engine

    @property
    def sessionmaker(self) -> async_sessionmaker[AsyncSession]:
        """Session factory, for callers that manage their own transaction scope."""
        return self._sessionmaker

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        """Yield a session inside an explicit transaction.

        Commits on success, rolls back on failure, and always closes so the
        connection returns to the pool.

        The transaction is begun up front rather than left to SQLAlchemy's
        lazy autobegin, because the tenant context is bound with
        ``set_config(..., is_local => true)`` and *local* means "until this
        transaction ends". A statement that ran outside a transaction would
        bind the tenant to the pooled connection instead, where the next
        request to borrow it would inherit it. Making the boundary explicit
        means there is always a transaction for that scope to attach to.
        """
        session = self._sessionmaker()
        try:
            await session.begin()
            yield session
        except Exception:
            await session.rollback()
            raise
        else:
            await session.commit()
        finally:
            await session.close()

    @asynccontextmanager
    async def tenant_session(self, business_id: UUID) -> AsyncIterator[AsyncSession]:
        """Yield a session whose transaction is already bound to one tenant.

        The natural unit for a worker job: one transaction, one tenant, no
        ambient state to unwind afterwards because the binding dies with the
        transaction.
        """
        async with self.session() as session:
            await set_tenant_context(session, business_id)
            yield session

    async def dispose(self) -> None:
        """Close every pooled connection. Call once at shutdown."""
        await self._engine.dispose()
        logger.info("database.disposed")
