"""Enumerations and their PostgreSQL types.

Native PG enums are used rather than VARCHAR + CHECK: they are compact, and an
invalid value is rejected by the type system rather than by a constraint that
somebody can drop. ``values_callable`` stores the lowercase *values*
(``"owner"``), not SQLAlchemy's default of the member *names* (``"OWNER"``).

Each ``sa.Enum`` object is defined once and shared, so a type used by two
tables results in exactly one ``CREATE TYPE``.
"""

from __future__ import annotations

from enum import StrEnum

import sqlalchemy as sa


class MemberRole(StrEnum):
    """What a member may do inside a business.

    Persisted on ``business_members``. This is the *staff* roster only: a
    customer has no row here, and ``platform_admin`` is a property of the person
    rather than of any one business. Both of those live in
    :class:`ActingRole`, which is what authorisation actually checks.
    """

    OWNER = "owner"
    MANAGER = "manager"
    STAFF = "staff"


class ActingRole(StrEnum):
    """The role a user holds *for one business, on one request*.

    Not persisted as a column — it is resolved per request, because the answer
    depends on which business is being addressed. One person can be the owner of
    business A and a customer of business B, so "what is this user's role" is
    not a question with a single answer.

    Three sources, in the order they are consulted:

    ``PLATFORM_ADMIN``
        ``users.is_platform_admin`` — global, business-independent support
        access.
    ``OWNER`` / ``MANAGER`` / ``STAFF``
        a ``business_members`` row for this user at this business.
    ``CUSTOMER``
        a ``customers`` row, i.e. this person has booked here before.
    """

    PLATFORM_ADMIN = "platform_admin"
    OWNER = "owner"
    MANAGER = "manager"
    STAFF = "staff"
    CUSTOMER = "customer"

    @classmethod
    def of_member(cls, role: MemberRole) -> ActingRole:
        """Lift a persisted staff role into the acting-role space."""
        return cls(role.value)


class AppointmentStatus(StrEnum):
    """Lifecycle of a booking."""

    PENDING = "pending"
    CONFIRMED = "confirmed"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    NO_SHOW = "no_show"

    @property
    def blocks_the_calendar(self) -> bool:
        """Whether a booking in this state reserves its slot.

        Mirrors the ``WHERE`` clause of the appointments exclusion constraint;
        the database is the authority, this is for application-side checks.
        """
        return self in {AppointmentStatus.PENDING, AppointmentStatus.CONFIRMED}


class NotificationChannel(StrEnum):
    """Delivery channel for a customer message."""

    SMS = "sms"
    WHATSAPP = "whatsapp"
    EMAIL = "email"
    PUSH = "push"


class NotificationStatus(StrEnum):
    """Delivery state reported by the provider."""

    QUEUED = "queued"
    SENT = "sent"
    DELIVERED = "delivered"
    FAILED = "failed"


def _values(enum_type: type[StrEnum]) -> list[str]:
    return [member.value for member in enum_type]


MEMBER_ROLE_ENUM = sa.Enum(
    MemberRole,
    name="member_role",
    values_callable=_values,
)

APPOINTMENT_STATUS_ENUM = sa.Enum(
    AppointmentStatus,
    name="appointment_status",
    values_callable=_values,
)

NOTIFICATION_CHANNEL_ENUM = sa.Enum(
    NotificationChannel,
    name="notification_channel",
    values_callable=_values,
)

NOTIFICATION_STATUS_ENUM = sa.Enum(
    NotificationStatus,
    name="notification_status",
    values_callable=_values,
)

BLOCKING_APPOINTMENT_STATUSES: tuple[AppointmentStatus, ...] = (
    AppointmentStatus.PENDING,
    AppointmentStatus.CONFIRMED,
)
"""Statuses that reserve a slot — kept in sync with the exclusion constraint."""
