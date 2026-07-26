"""Business lookup, and the membership rows authorisation is decided from.

Three repositories, split along the line RLS draws through the schema:

:class:`BusinessRepository`
    ``businesses`` is the tenant *itself*. It carries no ``business_id`` and no
    policy, because the public booking page has to resolve a salon by slug before
    any tenant context exists. Plain repository.
:class:`MembershipRepository`, :class:`CustomerRepository`
    ``business_members`` and ``customers`` are tenant-scoped and protected.
    Tenant-scoped repositories, which means the caller must have bound the tenant
    already or every query reads empty.
"""

from __future__ import annotations

from collections.abc import Sequence
from types import TracebackType
from typing import Self
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tenancy import set_tenant_context
from app.models import Business, BusinessMember, Customer, MemberRole
from app.repositories.tenant import TenantRepository


class BusinessRepository:
    """Resolves and creates tenants."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_slug(self, slug: str) -> Business | None:
        """Resolve a business by its public slug, active or not.

        Returns inactive businesses too. Whether a deactivated salon is a 404 is
        a policy decision, and it belongs in one place — the ``current_business``
        dependency — rather than being silently baked into every lookup.
        """
        result = await self.session.execute(select(Business).where(Business.slug == slug))
        return result.scalar_one_or_none()

    async def get(self, business_id: UUID) -> Business | None:
        """Resolve a business by id."""
        result = await self.session.execute(select(Business).where(Business.id == business_id))
        return result.scalar_one_or_none()

    async def slug_taken(self, slug: str) -> bool:
        """Whether ``slug`` is already in use.

        Advisory only: the unique constraint is the authority, and two concurrent
        registrations can both pass this check. Registration retries on the
        ``IntegrityError`` rather than trusting this answer.
        """
        result = await self.session.execute(
            select(func.count()).select_from(Business).where(Business.slug == slug)
        )
        return int(result.scalar_one()) > 0

    async def add(self, business: Business) -> Business:
        """Persist a new tenant and flush so its id is available."""
        self.session.add(business)
        await self.session.flush()
        return business


class SlugTakenError(Exception):
    """A business insert lost the race for its slug. Retry with another."""


class RegistrationRepository:
    """Creates a tenant and its first owner together.

    Onboarding is the one operation that has to *establish* a tenant context
    rather than run inside one, which is why it does not go through
    :class:`MembershipRepository`: that class needs a ``business_id`` at
    construction time, and here the business does not exist yet.

    The ordering below is forced by the schema, not chosen: ``business_members``
    has an RLS policy with a ``WITH CHECK`` clause, so the membership insert is
    rejected unless ``app.current_business_id`` already names the business the row
    belongs to.
    """

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def claim_slug(self, business: Business) -> Business:
        """Insert ``business``, reporting a lost slug race as :class:`SlugTakenError`.

        The insert runs inside a savepoint. Without one, the ``IntegrityError``
        would poison the whole transaction and the retry would fail on a
        different error than the one it was written to handle — taking the new
        user's account down with it.
        """
        try:
            async with _Savepoint(self.session):
                self.session.add(business)
                await self.session.flush()
        except IntegrityError as exc:
            self.session.expunge(business)
            raise SlugTakenError(business.slug) from exc
        return business

    async def add_owner(self, business: Business, *, user_id: UUID) -> BusinessMember:
        """Bind the new tenant and file its first membership row."""
        await set_tenant_context(self.session, business.id)

        member = BusinessMember(
            business_id=business.id,
            user_id=user_id,
            role=MemberRole.OWNER,
            # The founder is assumed to cut hair until they say otherwise; a
            # solo barber who had to opt in would have an empty booking page.
            is_bookable=True,
            display_order=0,
        )
        self.session.add(member)
        await self.session.flush()
        return member


class _Savepoint:
    """``begin_nested`` as an async context manager that always releases.

    SQLAlchemy's own nested-transaction context manager commits on exit, which is
    what is wanted; this wrapper exists only so the failure path is explicit at
    the call site above.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def __aenter__(self) -> Self:
        self._savepoint = await self._session.begin_nested()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._savepoint.is_active:
            if exc_type is None:
                await self._savepoint.commit()
            else:
                await self._savepoint.rollback()


class MembershipRepository(TenantRepository[BusinessMember]):
    """Staff roster for one business."""

    model = BusinessMember

    async def for_user(self, user_id: UUID) -> BusinessMember | None:
        """Return this user's membership of the bound business, if any.

        The authorisation primitive: no row, no staff role. Built on
        ``self.select()``, so the ``business_id`` predicate is already present and
        cannot be forgotten — and RLS refuses the query outright if no tenant is
        bound.
        """
        statement = self.select().where(BusinessMember.user_id == user_id)
        result = await self.session.execute(statement)
        return result.scalar_one_or_none()

    async def roster(self, *, limit: int = 100, offset: int = 0) -> Sequence[BusinessMember]:
        """Every member of the bound business, in display order."""
        statement = (
            self.select()
            .order_by(BusinessMember.display_order, BusinessMember.created_at)
            .limit(limit)
            .offset(offset)
        )
        result = await self.session.execute(statement)
        return list(result.scalars().all())

    async def create(
        self,
        *,
        user_id: UUID,
        role: MemberRole,
        is_bookable: bool = True,
        display_order: int = 0,
    ) -> BusinessMember:
        """Add a user to the bound business's roster."""
        member = BusinessMember(
            business_id=self.business_id,
            user_id=user_id,
            role=role,
            is_bookable=is_bookable,
            display_order=display_order,
        )
        return await self.add(member)


class CustomerRepository(TenantRepository[Customer]):
    """Customer records for one business."""

    model = Customer

    async def for_user(self, user_id: UUID) -> Customer | None:
        """Return this person's customer record at the bound business, if any."""
        statement = self.select().where(Customer.user_id == user_id)
        result = await self.session.execute(statement)
        return result.scalar_one_or_none()

    async def get_or_create_for(self, *, user_id: UUID, full_name: str, phone: str) -> Customer:
        """Return this person's record here, creating or claiming one as needed.

        A walk-in taken down by the receptionist has a record with no
        ``user_id``. When that person later signs in, the row is *claimed* rather
        than duplicated — the unique constraint on ``(business_id, phone_e164)``
        would reject the duplicate anyway, and their visit history should follow
        them into the account.
        """
        existing = await self.for_user(user_id)
        if existing is not None:
            return existing

        by_phone = await self.session.execute(self.select().where(Customer.phone_e164 == phone))
        claimable = by_phone.scalar_one_or_none()
        if claimable is not None:
            if claimable.user_id is None:
                claimable.user_id = user_id
                await self.session.flush()
            return claimable

        return await self.add(
            Customer(
                business_id=self.business_id, user_id=user_id, full_name=full_name, phone_e164=phone
            )
        )
