"""Resolving what one user may do at one business.

Authorisation here is **per business, not global**. The same person can be the
owner of Alpha Salon and a customer of Beta Salon, so "what is this user's role"
is not a well-formed question — only "what is this user's role *at this
business*" is. That pairing is resolved on every request, from the database,
which is also why a demotion takes effect on the next request rather than at the
next sign-in.

Three sources, consulted in order:

1. ``users.is_platform_admin`` — global support access, no membership needed.
2. A ``business_members`` row — owner, manager or staff at this salon.
3. Otherwise :attr:`~app.models.enums.ActingRole.CUSTOMER`.

**Why customer is the floor rather than a fourth lookup that can fail.** The
booking page is public: being a customer of a salon is the *default* relationship
with it, not a privilege that has to be granted. Requiring an existing
``customers`` row would mean nobody could ever make their first booking. The row
is looked up anyway, because a returning customer's id is useful downstream — but
its absence is not a refusal.

Nothing here is a permission check. This module answers *what role*; the
dependencies in :mod:`app.core.dependencies` decide whether that role is enough,
and — importantly — whether a refusal should read as 403 or 404.
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from app.core.logging import get_logger
from app.core.principal import ActingRole, BusinessActor, Principal
from app.repositories.business import CustomerRepository, MembershipRepository

logger = get_logger("app.authorization")


@dataclass(frozen=True, slots=True)
class RoleResolver:
    """Resolves a principal's role at the one business its repositories are bound to.

    Both repositories are tenant-scoped, so the tenant must already be bound to
    the transaction. That ordering is deliberate and is enforced by the
    dependency graph: bind the tenant, read the membership, *then* refuse. The
    binding itself grants nothing — it only scopes the transaction — and the
    membership read is impossible without it.
    """

    memberships: MembershipRepository
    customers: CustomerRepository
    business_id: UUID

    async def resolve(self, principal: Principal) -> BusinessActor:
        """Return the role ``principal`` holds at this business.

        Never fails. A caller with no relationship to the business resolves as a
        customer, which is what the public booking page needs; every route that
        requires more than that refuses on its own terms.
        """
        if principal.is_platform_admin:
            # Short-circuited before any membership read: the point of the role is
            # to work at tenants where support holds no membership at all.
            logger.info(
                "authorization.platform_admin_access",
                extra={"user_id": str(principal.user_id), "business_id": str(self.business_id)},
            )
            return BusinessActor(
                principal=principal,
                business_id=self.business_id,
                role=ActingRole.PLATFORM_ADMIN,
            )

        membership = await self.memberships.for_user(principal.user_id)
        if membership is not None:
            return BusinessActor(
                principal=principal,
                business_id=self.business_id,
                role=ActingRole.of_member(membership.role),
                member_id=membership.id,
            )

        # Looked up for the id, not for permission: a first-time visitor with no
        # record is still a customer.
        customer = await self.customers.for_user(principal.user_id)
        return BusinessActor(
            principal=principal,
            business_id=self.business_id,
            role=ActingRole.CUSTOMER,
            customer_id=customer.id if customer is not None else None,
        )
