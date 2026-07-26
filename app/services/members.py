"""The staff roster of one business.

Small on purpose. It exists because the authorisation layer needs real resources
to protect — a permission model with no endpoints behind it is untested by
construction — and because "a barber may edit their own row, a manager may edit
anybody's" is the canonical shape of
:func:`~app.core.dependencies.require_self_or_role`.

The repository is tenant-scoped, so every lookup here is already confined to one
business. A member id from another salon reads as absent rather than as forbidden,
which is what lets the router answer 404 without checking anything itself.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from app.core.exceptions import NotFoundError
from app.core.logging import get_logger
from app.models import BusinessMember, MemberRole
from app.repositories.business import MembershipRepository

logger = get_logger("app.members")


@dataclass(frozen=True, slots=True)
class MemberView:
    """One roster entry, framework-agnostic."""

    id: UUID
    user_id: UUID
    role: MemberRole
    is_bookable: bool
    display_order: int

    @classmethod
    def of(cls, member: BusinessMember) -> MemberView:
        """Project an ORM row onto the service's own return type."""
        return cls(
            id=member.id,
            user_id=member.user_id,
            role=member.role,
            is_bookable=member.is_bookable,
            display_order=member.display_order,
        )


class MemberService:
    """Reads and updates the roster of the business it was built for."""

    def __init__(self, *, members: MembershipRepository) -> None:
        self._members = members

    async def roster(self, *, limit: int = 100, offset: int = 0) -> Sequence[MemberView]:
        """Every member of this business, in display order."""
        rows = await self._members.roster(limit=limit, offset=offset)
        return [MemberView.of(row) for row in rows]

    async def update(
        self,
        member_id: UUID,
        *,
        is_bookable: bool | None = None,
        display_order: int | None = None,
    ) -> MemberView:
        """Update one roster entry.

        ``None`` means "leave alone", so a caller can change one field without
        having to send the others back and risk clobbering a concurrent edit.

        Raises:
            NotFoundError: if no such member in *this* business. A member id
                belonging to another salon lands here, which is the whole point of
                the tenant-scoped repository.
        """
        member = await self._members.get(member_id)
        if member is None:
            raise NotFoundError("No such member.")

        if is_bookable is not None:
            member.is_bookable = is_bookable
        if display_order is not None:
            member.display_order = display_order

        await self._members.session.flush()
        logger.info("member.updated", extra={"member_id": str(member_id)})
        return MemberView.of(member)
