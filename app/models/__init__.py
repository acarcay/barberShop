"""SQLAlchemy ORM models.

Every model module MUST be imported here. Alembic's ``env.py`` imports this
package and nothing else, so a model that is not reachable from this file is
invisible to autogenerate and will silently never get a migration.

``TENANT_SCOPED_TABLES`` is derived from the mapper registry rather than
hand-listed, so a new tenant table cannot be forgotten when RLS policies are
audited.
"""

from app.models.appointment import NO_OVERLAP_CONSTRAINT, Appointment
from app.models.base import (
    TENANT_COLUMN,
    Base,
    CreatedAtMixin,
    TenantMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
)
from app.models.business import Business, BusinessMember
from app.models.consent import Consent
from app.models.customer import Customer
from app.models.enums import (
    BLOCKING_APPOINTMENT_STATUSES,
    ActingRole,
    AppointmentStatus,
    MemberRole,
    NotificationChannel,
    NotificationStatus,
)
from app.models.notification import NotificationLog
from app.models.schedule import TimeOff, WorkingHours
from app.models.service import Service, StaffService
from app.models.user import User

TENANT_SCOPED_MODELS: tuple[type[Base], ...] = (
    BusinessMember,
    Service,
    StaffService,
    WorkingHours,
    TimeOff,
    Customer,
    Appointment,
    NotificationLog,
    Consent,
)
"""Models carrying ``business_id``. These are the tables RLS protects."""

TENANT_SCOPED_TABLES: tuple[str, ...] = tuple(model.__tablename__ for model in TENANT_SCOPED_MODELS)

__all__ = [
    "BLOCKING_APPOINTMENT_STATUSES",
    "NO_OVERLAP_CONSTRAINT",
    "TENANT_COLUMN",
    "TENANT_SCOPED_MODELS",
    "TENANT_SCOPED_TABLES",
    "ActingRole",
    "Appointment",
    "AppointmentStatus",
    "Base",
    "Business",
    "BusinessMember",
    "Consent",
    "CreatedAtMixin",
    "Customer",
    "MemberRole",
    "NotificationChannel",
    "NotificationLog",
    "NotificationStatus",
    "Service",
    "StaffService",
    "TenantMixin",
    "TimeOff",
    "TimestampMixin",
    "UUIDPrimaryKeyMixin",
    "User",
    "WorkingHours",
]
