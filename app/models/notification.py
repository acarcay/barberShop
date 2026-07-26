"""Outbound message audit trail."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import ForeignKeyConstraint, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import (
    TENANT_FK_OVERLAPS,
    Base,
    CreatedAtMixin,
    TenantMixin,
    UUIDPrimaryKeyMixin,
)
from app.models.enums import (
    NOTIFICATION_CHANNEL_ENUM,
    NOTIFICATION_STATUS_ENUM,
    NotificationChannel,
    NotificationStatus,
)

if TYPE_CHECKING:
    from app.models.appointment import Appointment
    from app.models.business import Business


class NotificationLog(UUIDPrimaryKeyMixin, TenantMixin, CreatedAtMixin, Base):
    """One attempt to reach a customer.

    Append-only. ``provider_message_id`` is what makes a delivery webhook
    resolvable back to a row, and the whole table is what answers "we never got
    a reminder" a month later.
    """

    __tablename__ = "notification_log"
    __table_args__ = (
        # Composite, with an explicit column list on SET NULL. A bare SET NULL
        # would null *every* column of the key, including the NOT NULL
        # business_id, and deleting an appointment would fail outright.
        # PostgreSQL 15+ allows naming just the column to clear.
        ForeignKeyConstraint(
            ["appointment_id", "business_id"],
            ["appointments.id", "appointments.business_id"],
            name="fk_notification_log_appointment",
            ondelete="SET NULL (appointment_id)",
        ),
        Index("ix_notification_log_business_created", "business_id", "created_at"),
        Index("ix_notification_log_provider_message", "provider_message_id"),
    )

    # Null once the appointment is purged, but the delivery record survives.
    appointment_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True, index=True)
    channel: Mapped[NotificationChannel] = mapped_column(NOTIFICATION_CHANNEL_ENUM, nullable=False)
    template_name: Mapped[str] = mapped_column(String(100), nullable=False)
    recipient_phone: Mapped[str] = mapped_column(String(16), nullable=False)
    provider_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[NotificationStatus] = mapped_column(
        NOTIFICATION_STATUS_ENUM,
        nullable=False,
        default=NotificationStatus.QUEUED,
        server_default=NotificationStatus.QUEUED.value,
    )
    error_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Null while queued; set when the provider accepts the message.
    sent_at: Mapped[datetime | None] = mapped_column(nullable=True)

    business: Mapped[Business] = relationship(lazy="raise", overlaps=TENANT_FK_OVERLAPS)
    appointment: Mapped[Appointment | None] = relationship(
        back_populates="notifications", lazy="raise", overlaps=TENANT_FK_OVERLAPS
    )
