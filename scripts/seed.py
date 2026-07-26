"""Seed a demo business for local development.

    make seed

Idempotent: the demo business is deleted and rebuilt on every run, so the
script can be re-run after schema changes without unique-constraint noise.

Appointments are generated in *business local time* and converted to UTC on the
way in, which is the same path a real booking takes. They are laid out so no
two bookings for one member overlap — if that invariant ever breaks, the
exclusion constraint rejects the insert and this script fails loudly rather
than seeding impossible data.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import Database
from app.core.logging import configure_logging, get_logger
from app.core.security import hash_password
from app.models import (
    Appointment,
    AppointmentStatus,
    Business,
    BusinessMember,
    Consent,
    Customer,
    MemberRole,
    NotificationChannel,
    Service,
    StaffService,
    User,
    WorkingHours,
)
from app.models.schedule import MONDAY, SATURDAY, SUNDAY

logger = get_logger("scripts.seed")

DEMO_SLUG = "demo-berber"
DEMO_TIMEZONE = "Europe/Istanbul"
DEMO_PASSWORD = "demo-password-1234"  # noqa: S105 - local demo data only
COLOURING_SERVICE = "Saç boyama"


@dataclass(frozen=True, slots=True)
class ServiceSpec:
    """Blueprint for a demo service."""

    name: str
    duration_minutes: int
    price_minor_units: int
    buffer_after_minutes: int = 0
    description: str | None = None


SERVICE_SPECS: tuple[ServiceSpec, ...] = (
    ServiceSpec("Saç kesimi", 30, 45_000, 5, "Makine ve makas ile klasik kesim"),
    ServiceSpec("Sakal tıraşı", 20, 25_000, 5, "Ustura ile şekillendirme"),
    ServiceSpec("Saç + sakal", 45, 65_000, 10, "Kombine bakım"),
    ServiceSpec("Çocuk kesimi", 25, 30_000, 5, "12 yaş altı"),
    ServiceSpec("Saç boyama", 90, 120_000, 15, "Renk açma ve boyama"),
)

STAFF: tuple[tuple[str, str, str, MemberRole], ...] = (
    ("Emre Yılmaz", "emre@demo-berber.example", "+905321112233", MemberRole.OWNER),
    ("Kaan Demir", "kaan@demo-berber.example", "+905321112244", MemberRole.STAFF),
)
"""Name, email, phone, role. Email is the sign-in credential; the phone is
contact detail and the key a customer one-time code would resolve to."""

PLATFORM_ADMIN = ("Destek Ekibi", "admin@berber.example")
"""A support account, so the platform-admin path is reachable locally.

It holds no membership anywhere, which is the point: it should be able to act at
the demo salon without one.
"""

CUSTOMERS: tuple[tuple[str, str], ...] = (
    ("Ahmet Kaya", "+905331110001"),
    ("Mehmet Şahin", "+905331110002"),
    ("Zeynep Aydın", "+905331110003"),
    ("Elif Doğan", "+905331110004"),
    ("Burak Çelik", "+905331110005"),
)

# Monday-Friday 09:00-13:00 and 14:00-19:00 (the gap is lunch), Saturday
# 10:00-16:00 straight through, closed Sunday.
WEEKDAY_SHIFTS: tuple[tuple[time, time], ...] = (
    (time(9, 0), time(13, 0)),
    (time(14, 0), time(19, 0)),
)
SATURDAY_SHIFTS: tuple[tuple[time, time], ...] = ((time(10, 0), time(16, 0)),)

# Start times inside those shifts, chosen so the longest service (105 minutes
# with buffers) still finishes before the shift ends and none straddles lunch.
WEEKDAY_SLOTS: tuple[time, ...] = (
    time(9, 0),
    time(10, 30),
    time(14, 0),
    time(15, 30),
    time(17, 0),
)
SATURDAY_SLOTS: tuple[time, ...] = (time(10, 0), time(11, 30), time(13, 0), time(14, 0))

APPOINTMENT_COUNT = 10


async def _purge_existing(session: AsyncSession) -> None:
    """Remove a previous demo business so the script can be re-run."""
    existing = await session.scalar(select(Business).where(Business.slug == DEMO_SLUG))
    if existing is not None:
        # Appointments have ON DELETE RESTRICT toward members/services/
        # customers, so they must go before the cascade reaches those tables.
        await session.execute(delete(Appointment).where(Appointment.business_id == existing.id))
        await session.execute(delete(Business).where(Business.id == existing.id))

    # Staff identities are platform-level: deleting the business cascades to
    # business_members but leaves users behind, and their unique columns would
    # collide on the next run.
    #
    # Both identifiers are matched, not just the email. Email and phone are each
    # unique, so purging on one of them leaves the other holding a row from an
    # earlier run — which is exactly what happened when these accounts were
    # switched from phone-based to email-based sign-in.
    seeded_emails = [email for _, email, _, _ in STAFF] + [PLATFORM_ADMIN[1]]
    seeded_phones = [phone for _, _, phone, _ in STAFF]
    await session.execute(
        delete(User).where(or_(User.email.in_(seeded_emails), User.phone_e164.in_(seeded_phones)))
    )
    await session.flush()
    logger.info("seed.purged_existing", extra={"slug": DEMO_SLUG})


def _slot_start(day: date, index: int, tz: ZoneInfo) -> datetime:
    """Place appointment ``index`` on ``day`` at a real, bookable local time.

    Slots are picked from a fixed ladder that sits inside the working-hours
    shifts and steps over the lunch gap, so seeded bookings are ones the
    availability rules would actually have allowed.
    """
    ladder = SATURDAY_SLOTS if day.weekday() == SATURDAY else WEEKDAY_SLOTS
    local = datetime.combine(day, ladder[index % len(ladder)], tzinfo=tz)
    return local.astimezone(UTC)


async def _create_business(session: AsyncSession) -> Business:
    business = Business(
        slug=DEMO_SLUG,
        name="Demo Berber Salonu",
        description="Yerel geliştirme için örnek işletme.",
        address="Bağdat Caddesi No: 42, Kadıköy, İstanbul",
        latitude=Decimal("40.964220"),
        longitude=Decimal("29.075330"),
        timezone=DEMO_TIMEZONE,
        phone_e164="+902161234567",
        is_active=True,
    )
    session.add(business)
    await session.flush()
    return business


async def _create_platform_admin(session: AsyncSession) -> User:
    """A support identity with no membership anywhere.

    Deliberately unattached: it exists to prove that platform-admin access does
    not depend on a ``business_members`` row, which is the only reason the role
    exists.
    """
    full_name, email = PLATFORM_ADMIN
    admin = User(
        full_name=full_name,
        email=email,
        hashed_password=hash_password(DEMO_PASSWORD),
        is_active=True,
        is_platform_admin=True,
    )
    session.add(admin)
    await session.flush()
    return admin


async def _create_staff(session: AsyncSession, business: Business) -> list[BusinessMember]:
    members: list[BusinessMember] = []
    for order, (full_name, email, phone, role) in enumerate(STAFF):
        user = User(
            full_name=full_name,
            phone_e164=phone,
            email=email,
            hashed_password=hash_password(DEMO_PASSWORD),
            is_active=True,
        )
        session.add(user)
        await session.flush()

        member = BusinessMember(
            business_id=business.id,
            user_id=user.id,
            role=role,
            is_bookable=True,
            display_order=order,
        )
        session.add(member)
        members.append(member)
    await session.flush()
    return members


async def _create_services(session: AsyncSession, business: Business) -> list[Service]:
    services: list[Service] = []
    for order, spec in enumerate(SERVICE_SPECS):
        service = Service(
            business_id=business.id,
            name=spec.name,
            description=spec.description,
            duration_minutes=spec.duration_minutes,
            buffer_before_minutes=0,
            buffer_after_minutes=spec.buffer_after_minutes,
            price_minor_units=spec.price_minor_units,
            currency="TRY",
            is_active=True,
            display_order=order,
        )
        session.add(service)
        services.append(service)
    await session.flush()
    return services


def _link_staff_to_services(
    session: AsyncSession,
    business: Business,
    members: list[BusinessMember],
    services: list[Service],
) -> None:
    """Both staff perform everything except colouring, which only the owner does."""
    for member in members:
        for service in services:
            if service.name == COLOURING_SERVICE and member.role is not MemberRole.OWNER:
                continue
            session.add(
                StaffService(business_id=business.id, member_id=member.id, service_id=service.id)
            )


def _create_working_hours(
    session: AsyncSession, business: Business, members: list[BusinessMember]
) -> None:
    """Monday-Saturday, with the weekday lunch break expressed as a gap between rows."""
    for member in members:
        for weekday in range(MONDAY, SUNDAY):  # Monday..Saturday
            shifts = SATURDAY_SHIFTS if weekday == SATURDAY else WEEKDAY_SHIFTS
            for start_time, end_time in shifts:
                session.add(
                    WorkingHours(
                        business_id=business.id,
                        member_id=member.id,
                        weekday=weekday,
                        start_time=start_time,
                        end_time=end_time,
                    )
                )


async def _create_customers(session: AsyncSession, business: Business) -> list[Customer]:
    customers: list[Customer] = []
    now = datetime.now(tz=UTC)
    for full_name, phone in CUSTOMERS:
        customer = Customer(
            business_id=business.id,
            full_name=full_name,
            phone_e164=phone,
            notes=None,
        )
        session.add(customer)
        customers.append(customer)
    await session.flush()

    for customer in customers:
        session.add(
            Consent(
                business_id=business.id,
                customer_id=customer.id,
                channel=NotificationChannel.SMS,
                granted=True,
                granted_at=now,
            )
        )
    return customers


def _create_appointments(
    session: AsyncSession,
    business: Business,
    members: list[BusinessMember],
    services: list[Service],
    customers: list[Customer],
    tz: ZoneInfo,
) -> int:
    """Ten bookings across the coming week, alternating between the two staff.

    Each member walks its own ladder of 90-minute slots, so no two live
    bookings for one member can overlap - which is exactly what the exclusion
    constraint would otherwise reject.
    """
    today = datetime.now(tz=tz).date()
    statuses = (AppointmentStatus.CONFIRMED, AppointmentStatus.PENDING)

    for index in range(APPOINTMENT_COUNT):
        member = members[index % len(members)]
        day_offset = index // len(members)
        day = today + timedelta(days=day_offset + 1)
        if day.weekday() == SUNDAY:  # the shop is closed
            day += timedelta(days=1)

        service = services[index % len(services)]
        if service.name == COLOURING_SERVICE and member.role is not MemberRole.OWNER:
            service = services[0]

        starts_at = _slot_start(day, day_offset, tz)
        session.add(
            Appointment(
                business_id=business.id,
                member_id=member.id,
                service_id=service.id,
                customer_id=customers[index % len(customers)].id,
                starts_at=starts_at,
                ends_at=starts_at + timedelta(minutes=service.duration_minutes),
                status=statuses[index % len(statuses)],
                customer_note=None,
                # Buffers included: blocked_range is generated from them.
                **Appointment.snapshot_of(service),
            )
        )
    return APPOINTMENT_COUNT


async def seed(session: AsyncSession) -> Business:
    """Create the demo business and everything under it."""
    tz = ZoneInfo(DEMO_TIMEZONE)

    await _purge_existing(session)

    business = await _create_business(session)
    await _create_platform_admin(session)
    members = await _create_staff(session, business)
    services = await _create_services(session, business)
    _link_staff_to_services(session, business, members, services)
    _create_working_hours(session, business, members)
    customers = await _create_customers(session, business)
    appointments = _create_appointments(session, business, members, services, customers, tz)

    await session.flush()
    logger.info(
        "seed.completed",
        extra={
            "slug": business.slug,
            "members": len(members),
            "services": len(services),
            "customers": len(customers),
            "appointments": appointments,
        },
    )
    return business


async def main() -> None:
    """Entry point for ``make seed``.

    Connects with the *migration* credentials, not the application's. Creating
    a business is tenant onboarding — a platform operation that by definition
    happens before any tenant context exists — and the purge step deletes rows
    across businesses. Neither is expressible through the application role,
    whose whole purpose is that it cannot reach outside one tenant. Seeding is
    ops tooling and sits with migrations, not with request handling.
    """
    settings = get_settings()
    configure_logging(settings)
    database = Database(settings.migration_dsn)
    try:
        async with database.session() as session:
            await seed(session)
    finally:
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(main())
