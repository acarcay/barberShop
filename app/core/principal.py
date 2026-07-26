"""Who is making the request, and what they may do on it.

Two objects, and the split is the whole design:

:class:`Principal`
    *Who.* Built only from signed access-token claims. Carries no business,
    because a session is not scoped to one — the same person may be the owner of
    one salon and a customer of another, and asking them to sign in twice to be
    both is a worse product and no more secure.
:class:`BusinessActor`
    *What, here.* A principal plus the business this request addresses plus the
    role that follows. Resolved per request from ``business_members`` (or
    ``customers``), because that pairing is the only thing that can answer it.

The consequence worth stating plainly: **the token grants identity, never
authority**. A caller can name any business they like in the path; naming one
they have no relationship with produces a resolution that finds nothing.

Framework-agnostic on purpose: services and workers take these without
importing FastAPI.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final
from uuid import UUID

from app.models.enums import ActingRole, MemberRole

__all__ = ["ActingRole", "BusinessActor", "MemberRole", "Principal"]

_ROLE_RANK: Final[dict[ActingRole, int]] = {
    ActingRole.CUSTOMER: 0,
    ActingRole.STAFF: 1,
    ActingRole.MANAGER: 2,
    ActingRole.OWNER: 3,
    ActingRole.PLATFORM_ADMIN: 4,
}
"""Roles are ranked, not sets of permissions.

The staff roles nest cleanly — an owner can do anything a manager can, a manager
anything a staff member can — and a permission matrix would be more general and,
at this size, more machinery than the domain has.

Customer sits at the bottom rather than off to one side. That is a deliberate
simplification and it has one sharp edge: it makes staff a superset of customer,
so a rank test alone would let a manager through a customer-only route. Routes
that are genuinely customer-*only* (as opposed to customer-or-better) must name
the role exactly, which is what :meth:`BusinessActor.has_any_role` is for.
"""


@dataclass(frozen=True, slots=True)
class Principal:
    """The verified identity behind one request. No business, by construction."""

    user_id: UUID
    token_id: str
    is_platform_admin: bool = False


@dataclass(frozen=True, slots=True)
class BusinessActor:
    """A principal acting for one business, with the role that pairing implies."""

    principal: Principal
    business_id: UUID
    role: ActingRole
    member_id: UUID | None = None
    """The ``business_members`` row backing a staff role. ``None`` for customers
    and for platform admins, who hold no membership."""

    customer_id: UUID | None = None
    """The ``customers`` row backing a customer role, when there is one."""

    @property
    def user_id(self) -> UUID:
        """Shorthand for the identity behind this actor."""
        return self.principal.user_id

    @property
    def is_staff(self) -> bool:
        """True when the caller acts on behalf of the business."""
        return self.role in {ActingRole.OWNER, ActingRole.MANAGER, ActingRole.STAFF}

    @property
    def is_customer(self) -> bool:
        """True when the caller is booking for themselves."""
        return self.role is ActingRole.CUSTOMER

    def has_role(self, minimum: ActingRole) -> bool:
        """Whether this actor holds ``minimum`` or higher.

        Rank-based, so a route asks for the lowest role that may act rather than
        listing every role that qualifies. See the note on :data:`_ROLE_RANK`
        about customer-only routes.
        """
        return _ROLE_RANK[self.role] >= _ROLE_RANK[minimum]

    def has_any_role(self, *roles: ActingRole) -> bool:
        """Whether this actor's role is exactly one of ``roles``.

        Platform admins pass regardless: the role exists so support can act
        without a membership at every tenant, and enumerating it at each call
        site is how it gets forgotten at one of them.
        """
        if self.role is ActingRole.PLATFORM_ADMIN:
            return True
        return self.role in roles

    def owns_member(self, member_id: UUID) -> bool:
        """Whether ``member_id`` is this actor's own membership row.

        The "self" half of :func:`~app.core.dependencies.require_self_or_role`.
        A ``None`` member_id never matches, so a customer cannot pass by
        addressing a route with no member in the path.
        """
        return self.member_id is not None and self.member_id == member_id
