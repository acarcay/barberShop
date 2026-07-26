"""Generic repository base.

Repositories never commit. The transaction boundary belongs to the caller —
:meth:`app.core.database.Database.session` for HTTP requests, the job wrapper
for workers — so that a single request can span several repositories atomically.
``flush()`` is used where the caller needs server-generated values before the
commit lands.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, ClassVar

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.base import Base


class BaseRepository[ModelT: Base]:
    """CRUD primitives shared by concrete repositories.

    Subclasses set :attr:`model`::

        class TenantRepository(BaseRepository[Tenant]):
            model = Tenant
    """

    model: ClassVar[type[Any]]

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, primary_key: Any) -> ModelT | None:
        """Return an instance by primary key, or ``None``."""
        instance: ModelT | None = await self.session.get(self.model, primary_key)
        return instance

    async def list(self, *, limit: int = 100, offset: int = 0) -> Sequence[ModelT]:
        """Return a page of instances in insertion-agnostic order."""
        result = await self.session.execute(select(self.model).limit(limit).offset(offset))
        return list(result.scalars().all())

    async def add(self, instance: ModelT) -> ModelT:
        """Stage ``instance`` and flush so server defaults are populated."""
        self.session.add(instance)
        await self.session.flush()
        return instance

    async def delete(self, instance: ModelT) -> None:
        """Stage ``instance`` for deletion."""
        await self.session.delete(instance)
        await self.session.flush()
