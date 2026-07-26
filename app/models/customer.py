"""Per-business customer records."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import (
    TENANT_FK_OVERLAPS,
    Base,
    TenantMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
)

if TYPE_CHECKING:
    from app.models.appointment import Appointment
    from app.models.business import Business
    from app.models.consent import Consent
    from app.models.user import User


class Customer(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    """Someone who books at one particular business.

    Deliberately separate from :class:`~app.models.user.User`: a walk-in taken
    down by the receptionist has no account, and ``notes`` written by one shop
    must never be visible to another. ``user_id`` links the record to a
    platform identity once the person signs up.
    """

    __tablename__ = "customers"
    __table_args__ = (
        UniqueConstraint("business_id", "phone_e164", name="uq_customers_business_phone"),
        # Lets appointments and consents reference (id, business_id) together.
        UniqueConstraint("id", "business_id", name="uq_customers_id_business"),
    )

    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    full_name: Mapped[str] = mapped_column(String(200), nullable=False)
    phone_e164: Mapped[str] = mapped_column(String(16), nullable=False)
    # Staff-private: "prefers scissors over clippers", allergies, no-show history.
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    business: Mapped[Business] = relationship(
        back_populates="customers", lazy="raise", overlaps=TENANT_FK_OVERLAPS
    )
    user: Mapped[User | None] = relationship(back_populates="customer_profiles", lazy="raise")
    appointments: Mapped[list[Appointment]] = relationship(
        back_populates="customer", lazy="raise", overlaps=TENANT_FK_OVERLAPS
    )
    consents: Mapped[list[Consent]] = relationship(
        back_populates="customer",
        lazy="raise",
        cascade="all, delete-orphan",
        overlaps=TENANT_FK_OVERLAPS,
    )
