"""Platform-level identities.

``users`` is deliberately *not* tenant-scoped: one person may be staff at one
salon and a customer at another, and the same email or phone number must
resolve to a single identity. Per-business facts live in
:class:`~app.models.business.BusinessMember` and
:class:`~app.models.customer.Customer`, and the role that follows from them is
resolved per request — see :class:`~app.models.enums.ActingRole`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.business import BusinessMember
    from app.models.customer import Customer


class User(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A person who can sign in, however they got here.

    Two ways in, and a user may have arrived by either: staff register with an
    email and a password, customers with a phone number and a one-time code.
    Neither column is required on its own, so the check constraint enforces
    that at least one identifier exists — a row with neither could never
    authenticate and could never be found again.
    """

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            "email IS NOT NULL OR phone_e164 IS NOT NULL",
            name="email_or_phone_present",
        ),
        CheckConstraint(
            "email IS NULL OR email = lower(email)",
            name="email_is_lowercase",
        ),
    )

    # Stored lower-cased, and the constraint above keeps it that way: the unique
    # index is byte-wise, so "Ada@x.com" and "ada@x.com" would otherwise be two
    # accounts that both believe they own the address. Normalisation happens at
    # the schema edge, in app/schemas/auth.py.
    email: Mapped[str | None] = mapped_column(String(320), unique=True, nullable=True)
    # Null for staff who signed up by email and never gave a number.
    phone_e164: Mapped[str | None] = mapped_column(String(16), unique=True, nullable=True)
    # Null for customers who only ever authenticate with an SMS one-time code.
    hashed_password: Mapped[str | None] = mapped_column(String(255), nullable=True)
    full_name: Mapped[str] = mapped_column(String(200), nullable=False)
    is_active: Mapped[bool] = mapped_column(default=True, nullable=False)
    # Support and operations access, spanning every tenant. Global rather than a
    # membership row because it is a property of the person, not of any one
    # salon — and because granting it per business would mean granting it
    # thousands of times.
    is_platform_admin: Mapped[bool] = mapped_column(default=False, nullable=False)

    memberships: Mapped[list[BusinessMember]] = relationship(
        back_populates="user",
        lazy="raise",
    )
    customer_profiles: Mapped[list[Customer]] = relationship(
        back_populates="user",
        lazy="raise",
    )
