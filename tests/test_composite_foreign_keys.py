"""staff_services.business_id must agree with its parents.

The column is denormalised so that one RLS policy shape covers every table.
That makes it load-bearing for security, and a value nothing verifies is a
value that will eventually be wrong: a link filed under tenant A while pointing
at tenant B's member would be served to A by a policy doing exactly what it was
told.

Composite foreign keys close that off in the database, so no application bug
and no direct SQL can produce the mismatch.
"""

from __future__ import annotations

from datetime import time, timedelta

import pytest
from sqlalchemy import delete, insert, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ids import uuid7
from app.models import (
    Appointment,
    Consent,
    NotificationChannel,
    NotificationLog,
    StaffService,
    TimeOff,
    WorkingHours,
)
from app.models.schedule import MONDAY
from tests.factories import TenantFixture, make_appointment
from tests.test_exclusion_constraint import BASE_START

pytestmark = pytest.mark.integration


async def test_a_matching_link_is_accepted(session: AsyncSession, tenant: TenantFixture) -> None:
    session.add(
        StaffService(
            business_id=tenant.id,
            member_id=tenant.member.id,
            service_id=tenant.service.id,
        )
    )

    await session.flush()


async def test_a_link_whose_business_does_not_match_its_member_is_rejected(
    session: AsyncSession, tenant: TenantFixture, other_tenant: TenantFixture
) -> None:
    """Tenant B's business_id, tenant A's member: no such pair exists."""
    session.add(
        StaffService(
            business_id=other_tenant.id,
            member_id=tenant.member.id,
            service_id=other_tenant.service.id,
        )
    )

    with pytest.raises(IntegrityError, match="fk_staff_services_member"):
        await session.flush()


async def test_a_link_whose_business_does_not_match_its_service_is_rejected(
    session: AsyncSession, tenant: TenantFixture, other_tenant: TenantFixture
) -> None:
    session.add(
        StaffService(
            business_id=other_tenant.id,
            member_id=other_tenant.member.id,
            service_id=tenant.service.id,
        )
    )

    with pytest.raises(IntegrityError, match="fk_staff_services_service"):
        await session.flush()


async def test_the_database_rejects_it_even_bypassing_the_orm(
    session: AsyncSession, tenant: TenantFixture, other_tenant: TenantFixture
) -> None:
    """Raw INSERT — no model validation anywhere in the path.

    This is the case that matters: the guarantee has to hold against a psql
    session or a migration script, not only against code that goes through
    SQLAlchemy.
    """
    statement = insert(StaffService).values(
        id=uuid7(),
        business_id=other_tenant.id,
        member_id=tenant.member.id,
        service_id=tenant.service.id,
    )

    with pytest.raises(IntegrityError, match="fk_staff_services"):
        await session.execute(statement)


async def test_a_link_cannot_be_updated_across_tenants(
    session: AsyncSession, tenant: TenantFixture, other_tenant: TenantFixture
) -> None:
    link = StaffService(
        business_id=tenant.id, member_id=tenant.member.id, service_id=tenant.service.id
    )
    session.add(link)
    await session.flush()

    with pytest.raises(IntegrityError, match="fk_staff_services"):
        await session.execute(
            text("UPDATE staff_services SET business_id = :other WHERE id = :link_id"),
            {"other": other_tenant.id, "link_id": link.id},
        )


async def test_both_parents_carry_the_unique_constraint_the_composite_key_needs(
    session: AsyncSession,
) -> None:
    """Without these, the composite foreign keys cannot exist at all."""
    result = await session.execute(
        text(
            "SELECT conrelid::regclass::text AS table_name FROM pg_constraint "
            "WHERE contype = 'u' AND conname IN "
            "('uq_business_members_id_business', 'uq_services_id_business')"
        )
    )

    assert {row.table_name for row in result} == {"business_members", "services"}


# --- the same guarantee on every other tenant table -------------------------
#
# staff_services was fixed first; these tables carried the identical exposure.
# appointments is the one that mattered most: a booking filed under business A
# while its member, service and customer belonged to B was accepted by the
# database, and RLS would have served it to A.


async def test_an_appointment_cannot_borrow_another_tenants_member(
    session: AsyncSession, tenant: TenantFixture, other_tenant: TenantFixture
) -> None:
    booking = make_appointment(tenant, starts_at=BASE_START)
    booking.member_id = other_tenant.member.id
    session.add(booking)

    with pytest.raises(IntegrityError, match="fk_appointments_member"):
        await session.flush()


async def test_an_appointment_cannot_borrow_another_tenants_service(
    session: AsyncSession, tenant: TenantFixture, other_tenant: TenantFixture
) -> None:
    booking = make_appointment(tenant, starts_at=BASE_START)
    booking.service_id = other_tenant.service.id
    session.add(booking)

    with pytest.raises(IntegrityError, match="fk_appointments_service"):
        await session.flush()


async def test_an_appointment_cannot_borrow_another_tenants_customer(
    session: AsyncSession, tenant: TenantFixture, other_tenant: TenantFixture
) -> None:
    booking = make_appointment(tenant, starts_at=BASE_START)
    booking.customer_id = other_tenant.customer.id
    session.add(booking)

    with pytest.raises(IntegrityError, match="fk_appointments_customer"):
        await session.flush()


async def test_working_hours_cannot_belong_to_another_tenants_member(
    session: AsyncSession, tenant: TenantFixture, other_tenant: TenantFixture
) -> None:
    session.add(
        WorkingHours(
            business_id=tenant.id,
            member_id=other_tenant.member.id,
            weekday=MONDAY,
            start_time=time(9, 0),
            end_time=time(17, 0),
        )
    )

    with pytest.raises(IntegrityError, match="fk_working_hours_member"):
        await session.flush()


async def test_time_off_cannot_belong_to_another_tenants_member(
    session: AsyncSession, tenant: TenantFixture, other_tenant: TenantFixture
) -> None:
    session.add(
        TimeOff(
            business_id=tenant.id,
            member_id=other_tenant.member.id,
            starts_at=BASE_START,
            ends_at=BASE_START + timedelta(days=1),
        )
    )

    with pytest.raises(IntegrityError, match="fk_time_off_member"):
        await session.flush()


async def test_a_business_wide_closure_still_works(
    session: AsyncSession, tenant: TenantFixture
) -> None:
    """member_id is NULL, so MATCH SIMPLE skips the composite check entirely."""
    session.add(
        TimeOff(
            business_id=tenant.id,
            member_id=None,
            starts_at=BASE_START,
            ends_at=BASE_START + timedelta(days=1),
            reason="Bayram tatili",
        )
    )

    await session.flush()


async def test_consent_cannot_reference_another_tenants_customer(
    session: AsyncSession, tenant: TenantFixture, other_tenant: TenantFixture
) -> None:
    session.add(
        Consent(
            business_id=tenant.id,
            customer_id=other_tenant.customer.id,
            channel=NotificationChannel.SMS,
            granted=True,
        )
    )

    with pytest.raises(IntegrityError, match="fk_consents_customer"):
        await session.flush()


async def test_notification_log_cannot_reference_another_tenants_appointment(
    session: AsyncSession, tenant: TenantFixture, other_tenant: TenantFixture
) -> None:
    foreign_booking = make_appointment(other_tenant, starts_at=BASE_START)
    session.add(foreign_booking)
    await session.flush()

    session.add(
        NotificationLog(
            business_id=tenant.id,
            appointment_id=foreign_booking.id,
            channel=NotificationChannel.SMS,
            template_name="reminder",
            recipient_phone="+905330000009",
        )
    )

    with pytest.raises(IntegrityError, match="fk_notification_log_appointment"):
        await session.flush()


async def test_deleting_an_appointment_clears_only_the_log_reference(
    session: AsyncSession, tenant: TenantFixture
) -> None:
    """The trap in a composite SET NULL.

    A bare ``ON DELETE SET NULL`` nulls every column of the key — including the
    NOT NULL business_id — and the delete fails outright. The constraint names
    the single column to clear, so the delivery record survives its
    appointment, which is the entire reason notification_log is append-only.
    """
    booking = make_appointment(tenant, starts_at=BASE_START)
    session.add(booking)
    await session.flush()

    entry = NotificationLog(
        business_id=tenant.id,
        appointment_id=booking.id,
        channel=NotificationChannel.SMS,
        template_name="reminder",
        recipient_phone="+905330000010",
    )
    session.add(entry)
    await session.flush()

    await session.execute(delete(Appointment).where(Appointment.id == booking.id))
    await session.refresh(entry)

    assert entry.appointment_id is None
    assert entry.business_id == tenant.id
