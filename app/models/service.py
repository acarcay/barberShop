"""Bookable services and who performs them."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import (
    CheckConstraint,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import (
    TENANT_FK_OVERLAPS,
    Base,
    CreatedAtMixin,
    TenantMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
)

if TYPE_CHECKING:
    from app.models.appointment import Appointment
    from app.models.business import Business, BusinessMember

DEFAULT_CURRENCY = "TRY"


class Service(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    """Something a customer can book, e.g. "Saç kesimi"."""

    __tablename__ = "services"
    __table_args__ = (
        # Redundant given the primary key, but PostgreSQL requires a unique
        # constraint on exactly the referenced columns before a composite FK
        # may target them. This is what lets staff_services prove its
        # business_id matches its parent's.
        UniqueConstraint("id", "business_id", name="uq_services_id_business"),
        CheckConstraint("duration_minutes > 0", name="duration_positive"),
        CheckConstraint("buffer_before_minutes >= 0", name="buffer_before_non_negative"),
        CheckConstraint("buffer_after_minutes >= 0", name="buffer_after_non_negative"),
        CheckConstraint("price_minor_units >= 0", name="price_non_negative"),
        Index("ix_services_business_active_order", "business_id", "is_active", "display_order"),
    )

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    duration_minutes: Mapped[int] = mapped_column(nullable=False)
    # Setup and clean-down time that blocks the chair without being sold.
    buffer_before_minutes: Mapped[int] = mapped_column(default=0, nullable=False)
    buffer_after_minutes: Mapped[int] = mapped_column(default=0, nullable=False)
    # Minor units (kuruş) — never floats, which cannot represent 0.10 exactly.
    price_minor_units: Mapped[int] = mapped_column(nullable=False)
    currency: Mapped[str] = mapped_column(
        String(3), nullable=False, server_default=DEFAULT_CURRENCY
    )
    is_active: Mapped[bool] = mapped_column(default=True, nullable=False)
    display_order: Mapped[int] = mapped_column(default=0, nullable=False)

    business: Mapped[Business] = relationship(
        back_populates="services", lazy="raise", overlaps=TENANT_FK_OVERLAPS
    )
    staff_links: Mapped[list[StaffService]] = relationship(
        back_populates="service",
        lazy="raise",
        cascade="all, delete-orphan",
        # staff_services.business_id is written by the row itself and is shared
        # by both composite foreign keys, so several relationships legitimately
        # target it. Declaring the overlap is how SQLAlchemy is told that is
        # intended rather than an accidental double-write.
        overlaps="service_links,member,service",
    )
    appointments: Mapped[list[Appointment]] = relationship(
        back_populates="service", lazy="raise", overlaps=TENANT_FK_OVERLAPS
    )

    @property
    def total_block_minutes(self) -> int:
        """Wall-clock time the chair is occupied, buffers included."""
        return self.buffer_before_minutes + self.duration_minutes + self.buffer_after_minutes


class StaffService(UUIDPrimaryKeyMixin, TenantMixin, CreatedAtMixin, Base):
    """Which member performs which service.

    Carries ``business_id`` even though it is derivable from either parent, so
    that one RLS policy shape covers the whole schema. That denormalisation is
    load-bearing for security, which means it cannot be left unverified: the
    foreign keys below are *composite*, pairing each parent id with
    ``business_id``, so PostgreSQL rejects any row whose tenant disagrees with
    its member's or its service's. Without that, a bug could file a link under
    one tenant while pointing at another's rows — and RLS would faithfully
    serve it to the wrong business.
    """

    __tablename__ = "staff_services"
    __table_args__ = (
        UniqueConstraint("member_id", "service_id", name="uq_staff_services_member_service"),
        ForeignKeyConstraint(
            ["member_id", "business_id"],
            ["business_members.id", "business_members.business_id"],
            name="fk_staff_services_member",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["service_id", "business_id"],
            ["services.id", "services.business_id"],
            name="fk_staff_services_service",
            ondelete="CASCADE",
        ),
        Index("ix_staff_services_business_service", "business_id", "service_id"),
    )

    # No per-column ForeignKey: the composite constraints above supersede them.
    member_id: Mapped[uuid.UUID] = mapped_column(nullable=False, index=True)
    service_id: Mapped[uuid.UUID] = mapped_column(nullable=False)

    # See Service.staff_links for why the overlap is declared, not a smell.
    member: Mapped[BusinessMember] = relationship(
        back_populates="service_links", lazy="raise", overlaps="staff_links,service_links,service"
    )
    service: Mapped[Service] = relationship(
        back_populates="staff_links", lazy="raise", overlaps="staff_links,service_links,member"
    )
