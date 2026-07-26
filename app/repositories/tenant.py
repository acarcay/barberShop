"""Tenant-scoped repository base.

The failure mode this class exists to remove: a developer writes
``select(Appointment).where(Appointment.starts_at > now)``, forgets
``business_id``, and every salon can read every other salon's calendar. Code
review catches that most of the time, and "most of the time" is not a security
model.

So the base class never exposes an unfiltered query. :meth:`select` is the only
way in and it always carries the tenant predicate; every read and write below
is built on it. Subclasses extend that statement rather than starting a new
one::

    class AppointmentRepository(TenantRepository[Appointment]):
        model = Appointment

        async def upcoming(self, member_id: UUID) -> Sequence[Appointment]:
            stmt = self.select().where(Appointment.member_id == member_id)
            return list((await self.session.execute(stmt)).scalars())

RLS in the database is the second layer, for the case where somebody bypasses
this class entirely.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, ClassVar, cast
from uuid import UUID

from sqlalchemy import ColumnElement, CursorResult, Select, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import BinaryExpression

from app.core.exceptions import ForbiddenError
from app.models.base import PRIMARY_KEY_COLUMN, TENANT_COLUMN, Base


class TenantRepository[ModelT: Base]:
    """CRUD primitives that cannot execute without a ``business_id`` predicate."""

    model: ClassVar[type[Any]]

    def __init__(self, session: AsyncSession, business_id: UUID) -> None:
        self.session = session
        self.business_id = business_id

    # --- query construction ----------------------------------------------
    @property
    def tenant_filter(self) -> BinaryExpression[bool]:
        """The predicate every statement in this class carries."""
        filter_expression: BinaryExpression[bool] = self.model.business_id == self.business_id
        return filter_expression

    def select(self) -> Select[tuple[ModelT]]:
        """Start a SELECT already scoped to this tenant."""
        statement: Select[tuple[ModelT]] = select(self.model).where(self.tenant_filter)
        return statement

    # --- reads ------------------------------------------------------------
    async def get(self, entity_id: UUID) -> ModelT | None:
        """Return one row by id, or ``None`` if it belongs to another tenant.

        Note this is *not* ``session.get()``: identity-map lookups bypass the
        WHERE clause and would happily hand back another tenant's row.
        """
        result = await self.session.execute(self.select().where(self.model.id == entity_id))
        return result.scalar_one_or_none()

    async def list(
        self,
        *filters: ColumnElement[bool],
        limit: int = 100,
        offset: int = 0,
    ) -> Sequence[ModelT]:
        """Return a page of rows, optionally narrowed further."""
        statement = self.select().where(*filters).limit(limit).offset(offset)
        result = await self.session.execute(statement)
        return list(result.scalars().all())

    async def count(self, *filters: ColumnElement[bool]) -> int:
        """Count rows belonging to this tenant."""
        statement = (
            select(func.count()).select_from(self.model).where(self.tenant_filter).where(*filters)
        )
        result = await self.session.execute(statement)
        return int(result.scalar_one())

    async def exists(self, *filters: ColumnElement[bool]) -> bool:
        """Whether any row matches, within this tenant."""
        return await self.count(*filters) > 0

    # --- writes -----------------------------------------------------------
    async def add(self, instance: ModelT) -> ModelT:
        """Stamp the tenant onto ``instance``, persist it and flush.

        A pre-set ``business_id`` belonging to somebody else is rejected rather
        than silently overwritten — that mismatch means the calling code is
        confused about which tenant it is serving.
        """
        # Accessed by name rather than as an attribute: ModelT is bound to Base,
        # which carries no business_id — the column comes from TenantMixin, and
        # Python has no way to express "Base and TenantMixin" as one bound.
        current: UUID | None = getattr(instance, TENANT_COLUMN, None)
        if current is None:
            setattr(instance, TENANT_COLUMN, self.business_id)
        elif current != self.business_id:
            msg = "Refusing to write a row belonging to a different business."
            raise ForbiddenError(msg)

        self.session.add(instance)
        await self.session.flush()
        return instance

    async def delete(self, instance: ModelT) -> None:
        """Delete a row after confirming it belongs to this tenant.

        Routed through :meth:`delete_by_id` rather than ``session.delete()``:
        the ORM would emit ``DELETE ... WHERE id = ?`` with no tenant predicate,
        which is exactly the shape of statement this class exists to prevent.
        Related rows are removed by the FK cascades declared in the models.
        """
        if getattr(instance, TENANT_COLUMN, None) != self.business_id:
            msg = "Refusing to delete a row belonging to a different business."
            raise ForbiddenError(msg)
        entity_id: UUID = getattr(instance, PRIMARY_KEY_COLUMN)
        await self.delete_by_id(entity_id)
        self.session.expunge(instance)

    async def delete_by_id(self, entity_id: UUID) -> int:
        """Delete one row by id within this tenant. Returns rows removed."""
        statement = delete(self.model).where(self.tenant_filter).where(self.model.id == entity_id)
        # DML always yields a CursorResult; the generic signature cannot say so.
        result = cast(CursorResult[Any], await self.session.execute(statement))
        await self.session.flush()
        return int(result.rowcount)
