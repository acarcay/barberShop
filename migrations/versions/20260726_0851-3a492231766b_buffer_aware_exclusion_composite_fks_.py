"""buffer aware exclusion, composite fks, app role login

Three corrections to the initial schema:

1. The exclusion constraint ignored service buffers, so two bookings could each
   land inside the other's cleanup window and both be accepted. Buffers are now
   snapshotted onto the appointment and the constraint operates on a generated
   ``blocked_range`` built from them.
2. ``staff_services.business_id`` was denormalised for RLS but unverified.
   Composite foreign keys now make a mismatched tenant impossible.
3. ``berber_app`` was NOLOGIN, so the application connected as the owner and
   RLS was never enforced against it. The role gains LOGIN with a password
   taken from DATABASE_URL.

Revision ID: 3a492231766b
Revises: a9d792a25493
Create Date: 2026-07-26 08:51:31.191800+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.core.config import get_settings

revision: str = "3a492231766b"
down_revision: str | None = "a9d792a25493"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NO_OVERLAP_CONSTRAINT = "excl_appointments_member_no_overlap"
APP_ROLE = "berber_app"

# A generated column must be immutable. `timestamptz - interval` is merely
# STABLE (it depends on the session TimeZone), so the arithmetic is done on UTC
# wall-clock time -- timezone(text, ...) is immutable both ways -- and converted
# back. Same instants, provably immutable form.
BLOCKED_RANGE_EXPRESSION = (
    "tstzrange("
    "timezone('UTC', timezone('UTC', starts_at) - make_interval(mins => buffer_before_minutes)), "
    "timezone('UTC', timezone('UTC', ends_at) + make_interval(mins => buffer_after_minutes))"
    ")"
)

BLOCKING_STATUSES = "status IN ('pending', 'confirmed')"


def _quote_literal(value: str) -> str:
    """Single-quote a string for use in DDL, doubling any embedded quotes."""
    escaped = value.replace("'", "''")
    return f"'{escaped}'"


def upgrade() -> None:
    _upgrade_blocked_range()
    _upgrade_composite_foreign_keys()
    _upgrade_application_role()


def downgrade() -> None:
    _downgrade_application_role()
    _downgrade_composite_foreign_keys()
    _downgrade_blocked_range()


# ---------------------------------------------------------------------------
# 1. Buffer-aware exclusion constraint
# ---------------------------------------------------------------------------
def _upgrade_blocked_range() -> None:
    # Added with a default so existing rows stay valid, then backfilled from
    # the service each appointment was booked for. The default is dropped
    # afterwards: a snapshot column that silently defaults to zero is the very
    # failure this migration exists to remove.
    op.add_column(
        "appointments",
        sa.Column("buffer_before_minutes", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "appointments",
        sa.Column("buffer_after_minutes", sa.Integer(), nullable=False, server_default="0"),
    )
    op.execute("""
        UPDATE appointments a
           SET buffer_before_minutes = s.buffer_before_minutes,
               buffer_after_minutes  = s.buffer_after_minutes
          FROM services s
         WHERE s.id = a.service_id
    """)
    op.alter_column("appointments", "buffer_before_minutes", server_default=None)
    op.alter_column("appointments", "buffer_after_minutes", server_default=None)

    op.add_column(
        "appointments",
        sa.Column(
            "blocked_range",
            postgresql.TSTZRANGE(),
            sa.Computed(BLOCKED_RANGE_EXPRESSION, persisted=True),
            nullable=False,
        ),
    )

    # Backfilling widened existing rows. If that makes two live bookings
    # overlap, the constraint below refuses to build and the migration aborts —
    # the correct outcome, because it means genuine double-bookings are already
    # in the data and a human has to resolve them.
    # Raw SQL: alembic's drop_constraint has no type_ for EXCLUDE.
    op.execute(f"ALTER TABLE appointments DROP CONSTRAINT {NO_OVERLAP_CONSTRAINT}")
    op.execute(f"""
        ALTER TABLE appointments
          ADD CONSTRAINT {NO_OVERLAP_CONSTRAINT}
          EXCLUDE USING gist (member_id WITH =, blocked_range WITH &&)
          WHERE ({BLOCKING_STATUSES})
    """)


def _downgrade_blocked_range() -> None:
    op.execute(f"ALTER TABLE appointments DROP CONSTRAINT {NO_OVERLAP_CONSTRAINT}")
    op.execute(f"""
        ALTER TABLE appointments
          ADD CONSTRAINT {NO_OVERLAP_CONSTRAINT}
          EXCLUDE USING gist (member_id WITH =, tstzrange(starts_at, ends_at) WITH &&)
          WHERE ({BLOCKING_STATUSES})
    """)
    op.drop_column("appointments", "blocked_range")
    op.drop_column("appointments", "buffer_after_minutes")
    op.drop_column("appointments", "buffer_before_minutes")


# ---------------------------------------------------------------------------
# 2. Composite foreign keys on staff_services
# ---------------------------------------------------------------------------
def _upgrade_composite_foreign_keys() -> None:
    # Redundant given each table's primary key, but PostgreSQL requires a
    # unique constraint on exactly the referenced column pair.
    op.create_unique_constraint(
        "uq_business_members_id_business", "business_members", ["id", "business_id"]
    )
    op.create_unique_constraint("uq_services_id_business", "services", ["id", "business_id"])

    # The single-column keys are strictly weaker than the composites replacing
    # them, so they are dropped rather than kept alongside.
    op.drop_constraint(
        "fk_staff_services_member_id_business_members", "staff_services", type_="foreignkey"
    )
    op.drop_constraint(
        "fk_staff_services_service_id_services", "staff_services", type_="foreignkey"
    )

    op.create_foreign_key(
        "fk_staff_services_member",
        "staff_services",
        "business_members",
        ["member_id", "business_id"],
        ["id", "business_id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_staff_services_service",
        "staff_services",
        "services",
        ["service_id", "business_id"],
        ["id", "business_id"],
        ondelete="CASCADE",
    )


def _downgrade_composite_foreign_keys() -> None:
    op.drop_constraint("fk_staff_services_service", "staff_services", type_="foreignkey")
    op.drop_constraint("fk_staff_services_member", "staff_services", type_="foreignkey")

    op.create_foreign_key(
        "fk_staff_services_member_id_business_members",
        "staff_services",
        "business_members",
        ["member_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_staff_services_service_id_services",
        "staff_services",
        "services",
        ["service_id"],
        ["id"],
        ondelete="CASCADE",
    )

    op.drop_constraint("uq_services_id_business", "services", type_="unique")
    op.drop_constraint("uq_business_members_id_business", "business_members", type_="unique")


# ---------------------------------------------------------------------------
# 3. The application role gains LOGIN
# ---------------------------------------------------------------------------
def _upgrade_application_role() -> None:
    """Give the unprivileged role a password so the application can use it.

    Rotating it afterwards is an operational task (``ALTER ROLE ... PASSWORD``),
    not a migration: a credential baked into revision history is one nobody can
    change without a schema change.
    """
    settings = get_settings()
    password = _quote_literal(settings.application_db_password)
    op.execute(f"ALTER ROLE {APP_ROLE} WITH LOGIN PASSWORD {password}")

    # Re-assert the separation the initial migration established. GRANT ... ON
    # ALL TABLES sweeps up alembic_version, which the application has no
    # business reading and whose stray ACL previously blocked DROP ROLE on
    # downgrade. This stays deliberate, not incidental.
    op.execute(f"""
        DO $$
        BEGIN
            IF to_regclass('public.alembic_version') IS NOT NULL THEN
                REVOKE ALL ON TABLE alembic_version FROM {APP_ROLE};
            END IF;
        END
        $$
    """)


def _downgrade_application_role() -> None:
    op.execute(f"ALTER ROLE {APP_ROLE} WITH NOLOGIN PASSWORD NULL")
