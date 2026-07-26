"""Boot-time verification that the application's database role is unprivileged.

RLS policies are silently inert against a superuser or against the role that
owns the table — PostgreSQL exempts both. A deployment that points the
application at the migration credentials therefore loses tenant isolation with
no error, no log line and no behavioural difference until the day two
businesses see each other's customers.

The condition is cheap to check and impossible to notice by accident, so the
process refuses to start instead.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger

logger = get_logger("app.db.role")

_ROLE_QUERY = text("""
    SELECT current_user                                     AS role_name,
           (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) AS is_superuser,
           (SELECT bool_or(pg_has_role(current_user, c.relowner, 'USAGE'))
              FROM pg_class c
              JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = 'public'
               AND c.relkind = 'r'
               AND c.relname = ANY(:tenant_tables))         AS owns_tenant_tables
""")


class UnsafeDatabaseRoleError(RuntimeError):
    """Raised at start-up when the application role could bypass RLS."""


@dataclass(frozen=True, slots=True)
class RolePrivileges:
    """What the connected role can do, as far as RLS is concerned."""

    role_name: str
    is_superuser: bool
    owns_tenant_tables: bool

    @property
    def bypasses_rls(self) -> bool:
        """True when policies would not be enforced against this role."""
        return self.is_superuser or self.owns_tenant_tables


async def inspect_role(session: AsyncSession, tenant_tables: tuple[str, ...]) -> RolePrivileges:
    """Report the RLS-relevant privileges of the connected role."""
    result = await session.execute(_ROLE_QUERY, {"tenant_tables": list(tenant_tables)})
    row = result.one()
    return RolePrivileges(
        role_name=str(row.role_name),
        is_superuser=bool(row.is_superuser),
        owns_tenant_tables=bool(row.owns_tenant_tables),
    )


async def assert_least_privilege(
    session: AsyncSession, tenant_tables: tuple[str, ...]
) -> RolePrivileges:
    """Verify the role cannot bypass RLS, or refuse to continue.

    Raises:
        UnsafeDatabaseRoleError: if the role is a superuser or owns a
            tenant-scoped table.
    """
    privileges = await inspect_role(session, tenant_tables)

    if privileges.bypasses_rls:
        reason = "is a superuser" if privileges.is_superuser else "owns tenant-scoped tables"
        msg = (
            f"Refusing to start: the database role {privileges.role_name!r} {reason}, "
            "so Row Level Security would not be enforced against it. Point "
            "DATABASE_URL at the unprivileged application role and leave "
            "MIGRATION_DATABASE_URL as the owner."
        )
        raise UnsafeDatabaseRoleError(msg)

    logger.info(
        "db.role_verified",
        extra={"db_role": privileges.role_name, "rls_enforced": True},
    )
    return privileges
