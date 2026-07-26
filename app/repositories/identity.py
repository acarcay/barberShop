"""Reads and writes against the global identity tables.

``users`` carries no ``business_id`` and no RLS policy, so this is a plain
repository rather than a tenant-scoped one. That is not an oversight: one phone
number is one person, who may be staff at one salon and a customer at another,
and a table partitioned by tenant could not represent that.

The rule these methods follow, since none of them can lean on RLS:

    **Every lookup here answers "who is this?". None of them answers "may
    they?".**

Authorisation is a separate step, performed against ``business_members`` for the
business the request addresses — see
:class:`~app.repositories.business.MembershipRepository`.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import User


class IdentityRepository:
    """Finds and creates platform identities."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, user_id: UUID) -> User | None:
        """Load one user by id."""
        result = await self.session.execute(select(User).where(User.id == user_id))
        return result.scalar_one_or_none()

    async def get_by_email(self, email: str) -> User | None:
        """Find a user by email address.

        ``email`` is expected already lower-cased — normalisation happens at the
        schema edge, and the column carries a constraint that keeps stored values
        in the same form. A caller that skips normalisation gets a miss rather
        than a wrong match.
        """
        result = await self.session.execute(select(User).where(User.email == email))
        return result.scalar_one_or_none()

    async def get_by_phone(self, phone_e164: str) -> User | None:
        """Find a user by phone number."""
        result = await self.session.execute(select(User).where(User.phone_e164 == phone_e164))
        return result.scalar_one_or_none()

    async def create(
        self,
        *,
        full_name: str,
        email: str | None = None,
        phone_e164: str | None = None,
        hashed_password: str | None = None,
    ) -> User:
        """Register an identity that has not been seen before.

        No uniqueness check: the columns are unique in the database, and checking
        first would still race. The caller catches the ``IntegrityError`` — which
        is the only answer that cannot be stale.
        """
        user = User(
            full_name=full_name,
            email=email,
            phone_e164=phone_e164,
            hashed_password=hashed_password,
            is_active=True,
        )
        self.session.add(user)
        await self.session.flush()
        return user

    async def set_password(self, user: User, *, hashed_password: str) -> None:
        """Replace a user's password hash."""
        user.hashed_password = hashed_password
        await self.session.flush()
