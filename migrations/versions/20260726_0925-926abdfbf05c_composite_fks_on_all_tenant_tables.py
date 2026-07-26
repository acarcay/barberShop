"""composite fks on all tenant tables

Finishes what the previous revision started on ``staff_services``. Every
reference from a tenant-scoped row to another tenant-scoped row now pairs the
parent id with ``business_id``, so PostgreSQL rejects a child whose tenant
disagrees with its parent's.

Before this, a booking could be filed under business A while its member,
service and customer belonged to B -- verified against the live schema -- and
RLS would have served it to A, doing exactly what it was told. The same
exposure existed on working_hours, time_off, consents and notification_log.

Revision ID: 926abdfbf05c
Revises: 3a492231766b
Create Date: 2026-07-26 09:25:03.427143+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "926abdfbf05c"
down_revision: str | None = "3a492231766b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Parents that must expose (id, business_id) as a unique pair before anything
# can reference it. business_members and services gained theirs in the previous
# revision.
NEW_PARENT_UNIQUE_CONSTRAINTS: tuple[tuple[str, str], ...] = (
    ("customers", "uq_customers_id_business"),
    ("appointments", "uq_appointments_id_business"),
)

# (child, new constraint, old constraint, parent, child column, ON DELETE)
COMPOSITE_KEYS: tuple[tuple[str, str, str, str, str, str], ...] = (
    (
        "appointments",
        "fk_appointments_member",
        "fk_appointments_member_id_business_members",
        "business_members",
        "member_id",
        "RESTRICT",
    ),
    (
        "appointments",
        "fk_appointments_service",
        "fk_appointments_service_id_services",
        "services",
        "service_id",
        "RESTRICT",
    ),
    (
        "appointments",
        "fk_appointments_customer",
        "fk_appointments_customer_id_customers",
        "customers",
        "customer_id",
        "RESTRICT",
    ),
    (
        "working_hours",
        "fk_working_hours_member",
        "fk_working_hours_member_id_business_members",
        "business_members",
        "member_id",
        "CASCADE",
    ),
    # member_id is nullable here. PostgreSQL's default MATCH SIMPLE skips the
    # check entirely when any key column is NULL, so business-wide closures
    # keep working while member-specific absences are verified.
    (
        "time_off",
        "fk_time_off_member",
        "fk_time_off_member_id_business_members",
        "business_members",
        "member_id",
        "CASCADE",
    ),
    (
        "consents",
        "fk_consents_customer",
        "fk_consents_customer_id_customers",
        "customers",
        "customer_id",
        "CASCADE",
    ),
    # A bare SET NULL would clear *every* column of the key, including the NOT
    # NULL business_id, and deleting an appointment would then fail outright.
    # PostgreSQL 15+ allows naming the single column to clear.
    (
        "notification_log",
        "fk_notification_log_appointment",
        "fk_notification_log_appointment_id_appointments",
        "appointments",
        "appointment_id",
        "SET NULL (appointment_id)",
    ),
)


def upgrade() -> None:
    for table, constraint in NEW_PARENT_UNIQUE_CONSTRAINTS:
        op.create_unique_constraint(constraint, table, ["id", "business_id"])

    # Adding each key validates every existing row. A pre-existing mismatch
    # aborts the migration rather than being carried forward silently -- the
    # right outcome, because such a row is already visible to the wrong tenant.
    for child, new_name, old_name, parent, column, on_delete in COMPOSITE_KEYS:
        op.drop_constraint(old_name, child, type_="foreignkey")
        op.execute(
            f"ALTER TABLE {child} ADD CONSTRAINT {new_name} "
            f"FOREIGN KEY ({column}, business_id) "
            f"REFERENCES {parent} (id, business_id) ON DELETE {on_delete}"
        )


def downgrade() -> None:
    for child, new_name, old_name, parent, column, on_delete in reversed(COMPOSITE_KEYS):
        op.drop_constraint(new_name, child, type_="foreignkey")
        # The single-column form has no use for SET NULL's column list: there
        # is only one column left to clear.
        restored = "SET NULL" if on_delete.startswith("SET NULL") else on_delete
        op.execute(
            f"ALTER TABLE {child} ADD CONSTRAINT {old_name} "
            f"FOREIGN KEY ({column}) REFERENCES {parent} (id) ON DELETE {restored}"
        )

    for table, constraint in reversed(NEW_PARENT_UNIQUE_CONSTRAINTS):
        op.drop_constraint(constraint, table, type_="unique")
