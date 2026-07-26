"""Marketing/messaging consent records.

Consent is per business *and* per channel: agreeing to appointment reminders
by SMS from one salon is not agreement to WhatsApp marketing from another.
Rows are kept after revocation — ``revoked_at`` is set rather than the row
deleted — because proving consent *was* held at a past moment is the entire
point of the table under KVKK/GDPR.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import ForeignKeyConstraint, Index, Text
from sqlalchemy.dialects.postgresql import INET
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import TENANT_FK_OVERLAPS, Base, TenantMixin, UUIDPrimaryKeyMixin
from app.models.enums import NOTIFICATION_CHANNEL_ENUM, NotificationChannel

if TYPE_CHECKING:
    from app.models.business import Business
    from app.models.customer import Customer


class Consent(UUIDPrimaryKeyMixin, TenantMixin, Base):
    """Whether one customer accepts one channel from one business."""

    __tablename__ = "consents"
    __table_args__ = (
        # Composite: consent recorded under one tenant cannot point at another
        # tenant's customer -- the whole evidentiary value depends on that.
        ForeignKeyConstraint(
            ["customer_id", "business_id"],
            ["customers.id", "customers.business_id"],
            name="fk_consents_customer",
            ondelete="CASCADE",
        ),
        Index("ix_consents_business_customer_channel", "business_id", "customer_id", "channel"),
    )

    customer_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    channel: Mapped[NotificationChannel] = mapped_column(NOTIFICATION_CHANNEL_ENUM, nullable=False)
    granted: Mapped[bool] = mapped_column(nullable=False)
    granted_at: Mapped[datetime | None] = mapped_column(nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(nullable=True)
    # Evidence of how consent was captured.
    source_ip: Mapped[str | None] = mapped_column(INET, nullable=True)
    user_agent: Mapped[str | None] = mapped_column(Text, nullable=True)

    business: Mapped[Business] = relationship(lazy="raise", overlaps=TENANT_FK_OVERLAPS)
    customer: Mapped[Customer] = relationship(
        back_populates="consents", lazy="raise", overlaps=TENANT_FK_OVERLAPS
    )

    @property
    def is_active(self) -> bool:
        """True when consent is currently held."""
        return self.granted and self.revoked_at is None
