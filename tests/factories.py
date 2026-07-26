"""Builders for database test data.

Every builder produces globally unique phone numbers and slugs, so tests can
create as many tenants as they need without colliding with each other or with
the demo seed data.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import count
from typing import TYPE_CHECKING
from uuid import UUID

from app.core.security import hash_password
from app.models import (
    Appointment,
    AppointmentStatus,
    Business,
    BusinessMember,
    Customer,
    MemberRole,
    Service,
    User,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

_counter = count(1)

STAFF_PASSWORD = "correct-horse-battery-staple"  # noqa: S105 - test fixture credential
"""The password every factory-built staff user signs in with.

Hashed once per user with the real Argon2id parameters, which is the dominant
cost of building a tenant fixture — worth knowing if a test suddenly feels slow.
"""


def _unique(prefix: str) -> str:
    return f"{prefix}{next(_counter):06d}"


def _phone() -> str:
    return f"+9053{next(_counter):08d}"


def _email(prefix: str = "staff") -> str:
    """A unique, already-lower-cased address.

    Lower case is not cosmetic: ``users`` carries a check constraint that rejects
    anything else, because the unique index is byte-wise.
    """
    return f"{prefix}{next(_counter):06d}@example.org"


@dataclass(frozen=True, slots=True)
class TenantFixture:
    """One fully-populated business, ready to book against."""

    business: Business
    member: BusinessMember
    second_member: BusinessMember
    service: Service
    customer: Customer
    # Kept alongside the memberships because relationships are lazy="raise": a
    # test that wants the owner's email cannot reach it through member.user.
    owner_user: User
    staff_user: User

    @property
    def id(self) -> UUID:
        """The tenant discriminator under test."""
        return self.business.id

    @property
    def slug(self) -> str:
        """The path segment every per-business route is addressed by."""
        return self.business.slug

    @property
    def owner_email(self) -> str:
        """Sign-in address of the owner. Non-optional by construction here."""
        assert self.owner_user.email is not None
        return self.owner_user.email

    @property
    def staff_email(self) -> str:
        """Sign-in address of the plain staff member."""
        assert self.staff_user.email is not None
        return self.staff_user.email


async def create_tenant(session: AsyncSession, *, name: str = "Test Salon") -> TenantFixture:
    """Insert a business with two bookable members, a service and a customer."""
    business = Business(
        slug=_unique("salon-"),
        name=name,
        timezone="Europe/Istanbul",
        is_active=True,
    )
    session.add(business)
    await session.flush()

    members: list[BusinessMember] = []
    users: list[User] = []
    for index, role in enumerate((MemberRole.OWNER, MemberRole.STAFF)):
        user = User(
            full_name=f"{name} staff {index}",
            # Both identifiers: staff sign in with the email, and the phone is
            # what a customer one-time code would resolve to.
            email=_email(),
            phone_e164=_phone(),
            hashed_password=hash_password(STAFF_PASSWORD),
            is_active=True,
        )
        session.add(user)
        await session.flush()
        users.append(user)

        member = BusinessMember(
            business_id=business.id,
            user_id=user.id,
            role=role,
            is_bookable=True,
            display_order=index,
        )
        session.add(member)
        members.append(member)

    service = Service(
        business_id=business.id,
        name="Saç kesimi",
        duration_minutes=30,
        buffer_before_minutes=0,
        buffer_after_minutes=0,
        price_minor_units=45_000,
        currency="TRY",
        is_active=True,
        display_order=0,
    )
    session.add(service)

    customer = Customer(
        business_id=business.id,
        full_name=f"{name} customer",
        phone_e164=_phone(),
    )
    session.add(customer)
    await session.flush()

    return TenantFixture(
        business=business,
        member=members[0],
        second_member=members[1],
        service=service,
        customer=customer,
        owner_user=users[0],
        staff_user=users[1],
    )


def make_appointment(
    tenant: TenantFixture,
    *,
    starts_at: datetime,
    minutes: int = 30,
    member: BusinessMember | None = None,
    customer: Customer | None = None,
    service: Service | None = None,
    status: AppointmentStatus = AppointmentStatus.CONFIRMED,
    buffer_before_minutes: int | None = None,
    buffer_after_minutes: int | None = None,
) -> Appointment:
    """Build (but do not persist) an appointment for ``tenant``.

    Buffers default to the service's, mirroring what booking does. Passing them
    explicitly is how a test pins the *snapshot* independently of the service —
    the whole point of storing them on the row.
    """
    booked_member = member if member is not None else tenant.member
    booked_customer = customer if customer is not None else tenant.customer
    booked_service = service if service is not None else tenant.service

    snapshot = Appointment.snapshot_of(booked_service)
    if buffer_before_minutes is not None:
        snapshot["buffer_before_minutes"] = buffer_before_minutes
    if buffer_after_minutes is not None:
        snapshot["buffer_after_minutes"] = buffer_after_minutes

    return Appointment(
        business_id=tenant.business.id,
        member_id=booked_member.id,
        service_id=booked_service.id,
        customer_id=booked_customer.id,
        starts_at=starts_at,
        ends_at=starts_at + timedelta(minutes=minutes),
        status=status,
        **snapshot,
    )
