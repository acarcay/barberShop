"""Bookings.

Double-booking is prevented by a PostgreSQL exclusion constraint rather than by
an application-side availability check. Two concurrent requests can both read
an empty slot and both decide it is free; only the database can serialise that,
and it does so here without an explicit lock. The application check remains, to
produce a friendly 409 instead of an integrity error — but it is the optimism,
not the guarantee.

The constraint operates on :attr:`Appointment.blocked_range`, a stored
generated column that widens the booked interval by the snapshotted buffers.
Excluding buffers from the guarantee would mean any business configuring
cleanup time — normal for a barbershop — silently loses it: two bookings could
each land inside the other's buffer and both be accepted.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy import (
    CheckConstraint,
    Computed,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import TSTZRANGE, ExcludeConstraint, Range
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import (
    TENANT_FK_OVERLAPS,
    Base,
    TenantMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
)
from app.models.enums import APPOINTMENT_STATUS_ENUM, AppointmentStatus

if TYPE_CHECKING:
    from app.models.business import Business, BusinessMember
    from app.models.customer import Customer
    from app.models.notification import NotificationLog
    from app.models.service import Service

NO_OVERLAP_CONSTRAINT = "excl_appointments_member_no_overlap"
"""Name of the exclusion constraint, used to translate the error into a 409."""

BLOCKED_RANGE_EXPRESSION = (
    "tstzrange("
    "timezone('UTC', timezone('UTC', starts_at) - make_interval(mins => buffer_before_minutes)), "
    "timezone('UTC', timezone('UTC', ends_at) + make_interval(mins => buffer_after_minutes))"
    ")"
)
"""The generated ``blocked_range`` expression.

A generated column must be immutable, and ``timestamptz - interval`` is only
STABLE: interval arithmetic on an absolute instant depends on the session
TimeZone, because a day or month is not a fixed number of seconds.
``make_interval`` itself is immutable, as is ``timezone(text, ...)`` in both
directions, so the arithmetic is done on UTC wall-clock time and converted
back. UTC has no DST, and the intervals are minutes only, so this is the same
instant arithmetic — just expressed in a form PostgreSQL can prove immutable.
"""


class Appointment(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    """One booking of one service with one member."""

    __tablename__ = "appointments"
    __table_args__ = (
        # Lets notification_log hang a composite key off (id, business_id).
        UniqueConstraint("id", "business_id", name="uq_appointments_id_business"),
        # Composite keys, for the same reason as staff_services: business_id is
        # what RLS trusts, so every parent reference must prove it agrees.
        # Without these a booking could be filed under one business while its
        # member, service and customer belong to another, and the policy would
        # serve it to the wrong shop.
        ForeignKeyConstraint(
            ["member_id", "business_id"],
            ["business_members.id", "business_members.business_id"],
            name="fk_appointments_member",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["service_id", "business_id"],
            ["services.id", "services.business_id"],
            name="fk_appointments_service",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["customer_id", "business_id"],
            ["customers.id", "customers.business_id"],
            name="fk_appointments_customer",
            ondelete="RESTRICT",
        ),
        CheckConstraint("ends_at > starts_at", name="ends_after_starts"),
        # One member cannot hold two live bookings whose *blocked* ranges
        # overlap — buffers included, so cleanup time is protected by the same
        # guarantee as the appointment itself. Cancelled, completed and no-show
        # rows are excluded from the index, so a freed slot becomes immediately
        # bookable and history never blocks.
        ExcludeConstraint(
            (sa.literal_column("member_id"), "="),
            (sa.literal_column("blocked_range"), "&&"),
            name=NO_OVERLAP_CONSTRAINT,
            using="gist",
            where=sa.text("status IN ('pending', 'confirmed')"),
        ),
        # The staff calendar: one member's day, in order.
        Index("ix_appointments_business_member_starts", "business_id", "member_id", "starts_at"),
        # A customer's history, most recent first.
        Index(
            "ix_appointments_business_customer_starts",
            "business_id",
            "customer_id",
            sa.text("starts_at DESC"),
        ),
    )

    # No per-column ForeignKey: the composite constraints above supersede them.
    member_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    service_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    customer_id: Mapped[uuid.UUID] = mapped_column(nullable=False)

    # The booked range including buffers — what the exclusion constraint sees.
    starts_at: Mapped[datetime] = mapped_column(nullable=False)
    ends_at: Mapped[datetime] = mapped_column(nullable=False)

    status: Mapped[AppointmentStatus] = mapped_column(
        APPOINTMENT_STATUS_ENUM,
        nullable=False,
        default=AppointmentStatus.PENDING,
        server_default=AppointmentStatus.PENDING.value,
    )
    cancellation_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    customer_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Never shown to the customer.
    internal_note: Mapped[str | None] = mapped_column(Text, nullable=True)

    # --- snapshot ---------------------------------------------------------
    # Copied at booking time. Editing a service's price must not silently
    # rewrite what past customers were quoted, and a deleted service must not
    # erase what an old appointment was for.
    #
    # The buffers are snapshotted for a second reason beyond the audit trail:
    # blocked_range is generated from them, so reading them live from the
    # service would let an edit retroactively move the blocked window of every
    # existing booking — and, with it, whether those bookings are in conflict.
    service_name: Mapped[str] = mapped_column(String(200), nullable=False)
    duration_minutes: Mapped[int] = mapped_column(nullable=False)
    price_minor_units: Mapped[int] = mapped_column(nullable=False)
    buffer_before_minutes: Mapped[int] = mapped_column(nullable=False)
    buffer_after_minutes: Mapped[int] = mapped_column(nullable=False)

    # Read-only: PostgreSQL computes it on write and the ORM never sends it.
    blocked_range: Mapped[Range[datetime]] = mapped_column(
        TSTZRANGE,
        Computed(BLOCKED_RANGE_EXPRESSION, persisted=True),
        nullable=False,
    )

    cancelled_at: Mapped[datetime | None] = mapped_column(nullable=True)

    business: Mapped[Business] = relationship(
        back_populates="appointments", lazy="raise", overlaps=TENANT_FK_OVERLAPS
    )
    member: Mapped[BusinessMember] = relationship(
        back_populates="appointments", lazy="raise", overlaps=TENANT_FK_OVERLAPS
    )
    service: Mapped[Service] = relationship(
        back_populates="appointments", lazy="raise", overlaps=TENANT_FK_OVERLAPS
    )
    customer: Mapped[Customer] = relationship(
        back_populates="appointments", lazy="raise", overlaps=TENANT_FK_OVERLAPS
    )
    notifications: Mapped[list[NotificationLog]] = relationship(
        back_populates="appointment", lazy="raise", overlaps=TENANT_FK_OVERLAPS
    )

    @property
    def is_live(self) -> bool:
        """True when this booking currently reserves its slot."""
        return self.status.blocks_the_calendar

    @property
    def total_block_minutes(self) -> int:
        """Wall-clock minutes this booking occupies, buffers included."""
        return self.buffer_before_minutes + self.duration_minutes + self.buffer_after_minutes

    @classmethod
    def snapshot_of(cls, service: Service) -> dict[str, Any]:
        """The service fields an appointment must copy at booking time.

        Use this rather than assigning the columns by hand: a snapshot missing
        its buffers would produce a ``blocked_range`` narrower than the service
        actually needs, quietly reopening the gap this column exists to close.
        """
        return {
            "service_name": service.name,
            "duration_minutes": service.duration_minutes,
            "price_minor_units": service.price_minor_units,
            "buffer_before_minutes": service.buffer_before_minutes,
            "buffer_after_minutes": service.buffer_after_minutes,
        }
