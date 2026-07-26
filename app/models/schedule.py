"""Availability: recurring weekly hours and one-off absences."""

from __future__ import annotations

import uuid
from datetime import datetime, time
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, ForeignKeyConstraint, Index, Text, Time
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import (
    TENANT_FK_OVERLAPS,
    Base,
    CreatedAtMixin,
    TenantMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
)

if TYPE_CHECKING:
    from app.models.business import Business, BusinessMember

MONDAY = 0
SATURDAY = 5
SUNDAY = 6


class WorkingHours(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    """One contiguous shift for one member on one weekday.

    Stored as naive ``TIME`` interpreted in the *business* timezone, not UTC: a
    shop that opens at 09:00 opens at 09:00 through daylight-saving changes,
    which a fixed UTC offset would silently break.

    Split shifts are several rows. A 09:00-18:00 day with a 13:00-14:00 lunch
    break is two rows (09:00-13:00, 14:00-18:00) rather than a nullable break
    column, which generalises to any number of gaps.
    """

    __tablename__ = "working_hours"
    __table_args__ = (
        CheckConstraint(
            f"weekday BETWEEN {MONDAY} AND {SUNDAY}",
            name="weekday_in_range",
        ),
        CheckConstraint("end_time > start_time", name="end_after_start"),
        # Composite: the shift's tenant must be the member's tenant.
        ForeignKeyConstraint(
            ["member_id", "business_id"],
            ["business_members.id", "business_members.business_id"],
            name="fk_working_hours_member",
            ondelete="CASCADE",
        ),
        Index("ix_working_hours_business_member_weekday", "business_id", "member_id", "weekday"),
    )

    member_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    # ISO-8601 numbering shifted to zero: Monday=0 … Sunday=6, matching
    # datetime.weekday().
    weekday: Mapped[int] = mapped_column(nullable=False)
    start_time: Mapped[time] = mapped_column(Time(timezone=False), nullable=False)
    end_time: Mapped[time] = mapped_column(Time(timezone=False), nullable=False)

    business: Mapped[Business] = relationship(lazy="raise", overlaps=TENANT_FK_OVERLAPS)
    member: Mapped[BusinessMember] = relationship(
        back_populates="working_hours", lazy="raise", overlaps=TENANT_FK_OVERLAPS
    )


class TimeOff(UUIDPrimaryKeyMixin, TenantMixin, CreatedAtMixin, Base):
    """An absence that overrides working hours.

    ``member_id`` is null for a whole-business closure (public holiday,
    refurbishment), which avoids writing one row per member.
    """

    __tablename__ = "time_off"
    __table_args__ = (
        CheckConstraint("ends_at > starts_at", name="ends_after_starts"),
        # Composite, and nullable: PostgreSQL's default MATCH SIMPLE skips the
        # check entirely when member_id is NULL, so business-wide closures still
        # work while a member-specific absence must match its member's tenant.
        ForeignKeyConstraint(
            ["member_id", "business_id"],
            ["business_members.id", "business_members.business_id"],
            name="fk_time_off_member",
            ondelete="CASCADE",
        ),
        Index("ix_time_off_business_member_starts", "business_id", "member_id", "starts_at"),
    )

    member_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    starts_at: Mapped[datetime] = mapped_column(nullable=False)
    ends_at: Mapped[datetime] = mapped_column(nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    business: Mapped[Business] = relationship(lazy="raise", overlaps=TENANT_FK_OVERLAPS)
    member: Mapped[BusinessMember | None] = relationship(
        back_populates="time_off", lazy="raise", overlaps=TENANT_FK_OVERLAPS
    )

    @property
    def is_business_wide(self) -> bool:
        """True when this absence closes the whole shop."""
        return self.member_id is None
