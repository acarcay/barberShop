"""The database, not the application, is what makes double-booking impossible.

Two concurrent requests can both read an empty slot and both decide it is free.
Only PostgreSQL can serialise that, and these tests pin the exact boundary at
which it does.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Appointment, AppointmentStatus
from app.models.appointment import NO_OVERLAP_CONSTRAINT
from tests.factories import TenantFixture, make_appointment

pytestmark = pytest.mark.integration

BASE_START = datetime(2026, 9, 1, 9, 0, tzinfo=UTC)


async def test_overlapping_booking_for_the_same_member_is_rejected(
    session: AsyncSession, tenant: TenantFixture
) -> None:
    session.add(make_appointment(tenant, starts_at=BASE_START, minutes=60))
    await session.flush()

    # Starts 30 minutes in — squarely inside the first booking.
    session.add(make_appointment(tenant, starts_at=BASE_START + timedelta(minutes=30), minutes=60))

    with pytest.raises(IntegrityError) as error:
        await session.flush()

    assert NO_OVERLAP_CONSTRAINT in str(error.value)


async def test_identical_range_is_rejected(session: AsyncSession, tenant: TenantFixture) -> None:
    session.add(make_appointment(tenant, starts_at=BASE_START, minutes=45))
    await session.flush()

    session.add(make_appointment(tenant, starts_at=BASE_START, minutes=45))

    with pytest.raises(IntegrityError):
        await session.flush()


async def test_a_booking_starting_exactly_at_the_previous_end_is_allowed(
    session: AsyncSession, tenant: TenantFixture
) -> None:
    """tstzrange is half-open: [09:00, 10:00) and [10:00, 11:00) do not overlap."""
    session.add(make_appointment(tenant, starts_at=BASE_START, minutes=60))
    session.add(make_appointment(tenant, starts_at=BASE_START + timedelta(minutes=60), minutes=60))

    await session.flush()

    assert await session.scalar(
        Appointment.__table__.select().with_only_columns(Appointment.id).limit(1)
    )


async def test_the_same_slot_is_free_for_a_different_member(
    session: AsyncSession, tenant: TenantFixture
) -> None:
    """The constraint keys on member_id: two chairs work in parallel."""
    session.add(make_appointment(tenant, starts_at=BASE_START, minutes=60))
    session.add(
        make_appointment(tenant, starts_at=BASE_START, minutes=60, member=tenant.second_member)
    )

    await session.flush()


@pytest.mark.parametrize(
    "released_status",
    [AppointmentStatus.CANCELLED, AppointmentStatus.NO_SHOW, AppointmentStatus.COMPLETED],
)
async def test_a_released_slot_becomes_bookable_again(
    session: AsyncSession, tenant: TenantFixture, released_status: AppointmentStatus
) -> None:
    """The partial index covers only pending/confirmed, so history never blocks."""
    session.add(make_appointment(tenant, starts_at=BASE_START, minutes=60, status=released_status))
    await session.flush()

    session.add(make_appointment(tenant, starts_at=BASE_START, minutes=60))

    await session.flush()


async def test_cancelling_frees_the_slot_within_one_transaction(
    session: AsyncSession, tenant: TenantFixture
) -> None:
    booking = make_appointment(tenant, starts_at=BASE_START, minutes=60)
    session.add(booking)
    await session.flush()

    booking.status = AppointmentStatus.CANCELLED
    booking.cancelled_at = datetime.now(tz=UTC)
    await session.flush()

    session.add(make_appointment(tenant, starts_at=BASE_START, minutes=60))
    await session.flush()


async def test_a_backwards_range_is_rejected(session: AsyncSession, tenant: TenantFixture) -> None:
    """An inverted booking cannot be stored.

    Which mechanism rejects it changed when blocked_range arrived: the
    generated column is evaluated *before* constraints are checked, so
    ``tstzrange`` now raises on the inverted bounds and the
    ``ends_after_starts`` check never gets the chance. Both are DBAPIError
    subclasses; only the specific type differs. Worth knowing for any handler
    that maps database errors onto HTTP status codes.
    """
    booking = make_appointment(tenant, starts_at=BASE_START, minutes=60)
    booking.ends_at = BASE_START - timedelta(minutes=30)
    session.add(booking)

    with pytest.raises(DBAPIError, match=r"range lower bound|ends_after_starts"):
        await session.flush()


# --- buffers ---------------------------------------------------------------
#
# The gap the buffer columns close: with the constraint on
# tstzrange(starts_at, ends_at), two bookings a minute apart were both accepted
# even when the service needed ten minutes to clean the chair between them.


async def test_a_gap_smaller_than_the_combined_buffers_is_rejected(
    session: AsyncSession, tenant: TenantFixture
) -> None:
    """10 minutes after + 10 before needs a 20-minute gap; 15 is not enough."""
    session.add(
        make_appointment(
            tenant,
            starts_at=BASE_START,
            minutes=60,
            buffer_after_minutes=10,
            buffer_before_minutes=0,
        )
    )
    await session.flush()

    session.add(
        make_appointment(
            tenant,
            starts_at=BASE_START + timedelta(minutes=75),
            minutes=60,
            buffer_before_minutes=10,
            buffer_after_minutes=0,
        )
    )

    with pytest.raises(IntegrityError) as error:
        await session.flush()

    assert NO_OVERLAP_CONSTRAINT in str(error.value)


async def test_a_gap_of_exactly_the_combined_buffers_is_accepted(
    session: AsyncSession, tenant: TenantFixture
) -> None:
    """The boundary: blocked ranges touch but do not overlap."""
    session.add(
        make_appointment(
            tenant,
            starts_at=BASE_START,
            minutes=60,
            buffer_after_minutes=10,
            buffer_before_minutes=0,
        )
    )
    session.add(
        make_appointment(
            tenant,
            starts_at=BASE_START + timedelta(minutes=80),
            minutes=60,
            buffer_before_minutes=10,
            buffer_after_minutes=0,
        )
    )

    await session.flush()


async def test_zero_buffers_still_allow_genuinely_back_to_back_bookings(
    session: AsyncSession, tenant: TenantFixture
) -> None:
    """blocked_range must stay half-open when the buffers are zero."""
    session.add(
        make_appointment(
            tenant,
            starts_at=BASE_START,
            minutes=60,
            buffer_before_minutes=0,
            buffer_after_minutes=0,
        )
    )
    session.add(
        make_appointment(
            tenant,
            starts_at=BASE_START + timedelta(minutes=60),
            minutes=60,
            buffer_before_minutes=0,
            buffer_after_minutes=0,
        )
    )

    await session.flush()


async def test_the_blocked_range_matches_the_snapshotted_buffers(
    session: AsyncSession, tenant: TenantFixture
) -> None:
    booking = make_appointment(
        tenant,
        starts_at=BASE_START,
        minutes=60,
        buffer_before_minutes=15,
        buffer_after_minutes=20,
    )
    session.add(booking)
    await session.flush()
    await session.refresh(booking)

    assert booking.blocked_range.lower == BASE_START - timedelta(minutes=15)
    assert booking.blocked_range.upper == BASE_START + timedelta(minutes=80)


async def test_editing_the_service_does_not_move_an_existing_blocked_range(
    session: AsyncSession, tenant: TenantFixture
) -> None:
    """The snapshot is what the constraint sees — not the service's current value.

    Reading buffers live would let a settings change retroactively redefine
    whether bookings taken months ago were in conflict.
    """
    booking = make_appointment(
        tenant, starts_at=BASE_START, minutes=60, buffer_before_minutes=5, buffer_after_minutes=5
    )
    session.add(booking)
    await session.flush()
    original_range = booking.blocked_range

    tenant.service.buffer_before_minutes = 90
    tenant.service.buffer_after_minutes = 90
    await session.flush()
    await session.refresh(booking)

    assert booking.buffer_before_minutes == 5
    assert booking.buffer_after_minutes == 5
    assert booking.blocked_range == original_range

    # And the slot the enlarged service *would* have blocked is still bookable.
    session.add(
        make_appointment(
            tenant,
            starts_at=BASE_START + timedelta(minutes=70),
            minutes=30,
            buffer_before_minutes=5,
            buffer_after_minutes=5,
        )
    )
    await session.flush()
