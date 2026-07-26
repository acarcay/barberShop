"""The tenant root and its staff roster."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import ForeignKey, Index, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import (
    TENANT_FK_OVERLAPS,
    Base,
    CreatedAtMixin,
    TenantMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
)
from app.models.enums import MEMBER_ROLE_ENUM, MemberRole

if TYPE_CHECKING:
    from app.models.appointment import Appointment
    from app.models.customer import Customer
    from app.models.schedule import TimeOff, WorkingHours
    from app.models.service import Service, StaffService
    from app.models.user import User

DEFAULT_TIMEZONE = "Europe/Istanbul"


class Business(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """A barbershop or salon — the tenant itself.

    Carries no ``business_id`` and therefore no RLS policy: it must be
    resolvable by slug on the public booking page, before any tenant context
    exists. Everything it owns is tenant-scoped and protected.
    """

    __tablename__ = "businesses"

    slug: Mapped[str] = mapped_column(String(63), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    address: Mapped[str | None] = mapped_column(Text, nullable=True)
    latitude: Mapped[Decimal | None] = mapped_column(Numeric(9, 6), nullable=True)
    longitude: Mapped[Decimal | None] = mapped_column(Numeric(9, 6), nullable=True)
    # IANA name. Working hours are wall-clock times in this zone; every
    # timestamp elsewhere is UTC.
    timezone: Mapped[str] = mapped_column(
        String(64), nullable=False, server_default=DEFAULT_TIMEZONE
    )
    phone_e164: Mapped[str | None] = mapped_column(String(16), nullable=True)
    logo_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    is_active: Mapped[bool] = mapped_column(default=True, nullable=False)

    members: Mapped[list[BusinessMember]] = relationship(
        back_populates="business",
        lazy="raise",
        cascade="all, delete-orphan",
        overlaps=TENANT_FK_OVERLAPS,
    )
    services: Mapped[list[Service]] = relationship(
        back_populates="business",
        lazy="raise",
        cascade="all, delete-orphan",
        overlaps=TENANT_FK_OVERLAPS,
    )
    customers: Mapped[list[Customer]] = relationship(
        back_populates="business",
        lazy="raise",
        cascade="all, delete-orphan",
        overlaps=TENANT_FK_OVERLAPS,
    )
    appointments: Mapped[list[Appointment]] = relationship(
        back_populates="business",
        lazy="raise",
        cascade="all, delete-orphan",
        overlaps=TENANT_FK_OVERLAPS,
    )


class BusinessMember(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    """A user's role within one business."""

    __tablename__ = "business_members"
    __table_args__ = (
        UniqueConstraint("business_id", "user_id", name="uq_business_members_business_user"),
        # Redundant given the primary key; required so staff_services can hang
        # a composite foreign key off (id, business_id). See StaffService.
        UniqueConstraint("id", "business_id", name="uq_business_members_id_business"),
        Index("ix_business_members_business_bookable", "business_id", "is_bookable"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    role: Mapped[MemberRole] = mapped_column(MEMBER_ROLE_ENUM, nullable=False)
    # Owners and managers who never take chairs are not offered to customers.
    is_bookable: Mapped[bool] = mapped_column(default=True, nullable=False)
    display_order: Mapped[int] = mapped_column(default=0, nullable=False)

    business: Mapped[Business] = relationship(
        back_populates="members", lazy="raise", overlaps=TENANT_FK_OVERLAPS
    )
    user: Mapped[User] = relationship(back_populates="memberships", lazy="raise")
    working_hours: Mapped[list[WorkingHours]] = relationship(
        back_populates="member",
        lazy="raise",
        cascade="all, delete-orphan",
        overlaps=TENANT_FK_OVERLAPS,
    )
    time_off: Mapped[list[TimeOff]] = relationship(
        back_populates="member",
        lazy="raise",
        cascade="all, delete-orphan",
        overlaps=TENANT_FK_OVERLAPS,
    )
    service_links: Mapped[list[StaffService]] = relationship(
        back_populates="member",
        lazy="raise",
        cascade="all, delete-orphan",
        # See StaffService: business_id is shared by both composite keys.
        overlaps="staff_links,member,service",
    )
    appointments: Mapped[list[Appointment]] = relationship(back_populates="member", lazy="raise")
