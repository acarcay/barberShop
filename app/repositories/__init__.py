"""Data access. The only layer permitted to touch an ``AsyncSession``.

Tenant-scoped tables must be reached through :class:`TenantRepository`, which
cannot emit a query without a ``business_id`` predicate. Plain
:class:`BaseRepository` is for the two global tables (``users``,
``businesses``) only.
"""

from app.repositories.base import BaseRepository
from app.repositories.business import (
    BusinessRepository,
    CustomerRepository,
    MembershipRepository,
    RegistrationRepository,
)
from app.repositories.health import HealthRepository
from app.repositories.identity import IdentityRepository
from app.repositories.tenant import TenantRepository

__all__ = [
    "BaseRepository",
    "BusinessRepository",
    "CustomerRepository",
    "HealthRepository",
    "IdentityRepository",
    "MembershipRepository",
    "RegistrationRepository",
    "TenantRepository",
]
