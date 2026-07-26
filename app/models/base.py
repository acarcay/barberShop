"""Declarative base and shared column mixins.

Conventions every model inherits: deterministic constraint names (so Alembic
autogenerate produces stable, reversible migrations), UUIDv7 primary keys, and
timezone-aware timestamps.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Final

from sqlalchemy import DateTime, ForeignKey, MetaData, func
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import DeclarativeBase, Mapped, declared_attr, mapped_column

from app.core.ids import uuid7

NAMING_CONVENTION: Final[dict[str, str]] = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

TENANT_COLUMN: Final = "business_id"
"""The discriminator every tenant-scoped table carries."""

PRIMARY_KEY_COLUMN: Final = "id"
"""Every table in this schema is keyed by a single UUID column."""

TENANT_FK_OVERLAPS: Final = (
    "business,member,service,customer,appointment,"
    "members,services,customers,appointments,"
    "working_hours,time_off,consents,notifications,staff_links,service_links"
)
"""Relationships that legitimately share a child's ``business_id`` column.

Composite foreign keys pair every parent reference with ``business_id``, so
several relationships on the same row write that one column and SQLAlchemy
warns about the apparent double-write. The overlap is the design, not an
accident — and it is now backed by the database itself: an inconsistent
``business_id`` is rejected by the composite key, so the ORM's heuristic has a
hard constraint behind it. Declared once here rather than as fifteen bespoke
strings that would drift apart.
"""


class Base(DeclarativeBase):
    """Base class for every ORM model. ``Base.metadata`` is Alembic's target."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)

    # Declared as a ClassVar by DeclarativeBase; ruff cannot see the inherited
    # annotation, hence the suppression.
    type_annotation_map = {  # noqa: RUF012
        datetime: DateTime(timezone=True),
        uuid.UUID: postgresql.UUID(as_uuid=True),
        dict[str, Any]: postgresql.JSONB,
    }

    def __repr__(self) -> str:
        identifier = getattr(self, "id", None)
        return f"<{type(self).__name__} id={identifier!r}>"


class UUIDPrimaryKeyMixin:
    """Adds a time-ordered UUIDv7 primary key generated client-side."""

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)


class TimestampMixin:
    """Adds database-managed ``created_at`` / ``updated_at`` columns."""

    created_at: Mapped[datetime] = mapped_column(
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class CreatedAtMixin:
    """Adds only ``created_at``, for append-only tables."""

    created_at: Mapped[datetime] = mapped_column(
        server_default=func.now(),
        nullable=False,
    )


class TenantMixin:
    """Adds the non-null ``business_id`` discriminator.

    A model carrying this mixin is tenant-scoped, which means three things hold
    together: the column exists and is indexed, the row cascades when its
    business is deleted, and the migration puts an RLS policy on the table.
    Query-side enforcement is :class:`app.repositories.tenant.TenantRepository`.
    """

    @declared_attr
    @classmethod
    def business_id(cls) -> Mapped[uuid.UUID]:
        """Owning business. Declared per-subclass so each table gets its own FK."""
        return mapped_column(
            ForeignKey("businesses.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
