"""Business and roster wire contract."""

from __future__ import annotations

from typing import Self
from uuid import UUID

from pydantic import Field

from app.models.enums import MemberRole
from app.schemas.base import Schema
from app.services.members import MemberView


class MemberResponse(Schema):
    """One roster entry."""

    id: UUID
    user_id: UUID
    role: MemberRole
    is_bookable: bool
    display_order: int

    @classmethod
    def of(cls, member: MemberView) -> Self:
        """Map the service result onto the wire format."""
        return cls(
            id=member.id,
            user_id=member.user_id,
            role=member.role,
            is_bookable=member.is_bookable,
            display_order=member.display_order,
        )


class MemberUpdateRequest(Schema):
    """Change part of a roster entry.

    Every field is optional and ``None`` means "leave alone", so a barber toggling
    their own availability does not have to echo back the fields they are not
    touching — and cannot clobber a concurrent edit to one of them.
    """

    is_bookable: bool | None = None
    display_order: int | None = Field(default=None, ge=0, le=9999)
