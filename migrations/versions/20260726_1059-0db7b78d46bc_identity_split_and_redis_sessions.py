"""identity split and redis sessions

Three changes, all on the global side of the schema. No tenant-scoped table is
touched, so no RLS policy needs revisiting.

**1. Platform admins.** A global support role, on ``users`` rather than as a
fourth ``member_role``: it is a property of the person, not of any one salon, and
granting it per business would mean granting it once per tenant forever.

**2. Email or phone, not both required.** Staff register with an email, customers
with a phone number, and neither column can be NOT NULL any more. The check
constraint keeps the pair from being empty -- a row with no identifier could
never authenticate and could never be found again. A second constraint pins
emails to lower case: the unique index is byte-wise, so without it ``Ada@x.com``
and ``ada@x.com`` are two accounts that both believe they own the address.

**3. ``refresh_tokens`` is dropped.** Sessions moved to Redis, where the 30-day
TTL is the whole storage policy -- see ``app/services/sessions.py``. The trade is
deliberate and worth writing down: what is lost is queryable session history (the
"your devices" screen) and durability across a Redis flush; what is gained is that
rotation no longer writes to PostgreSQL once per access-token lifetime per
signed-in user, and that expiry needs neither a column nor a sweep job.

The downgrade recreates the table, empty. Sessions are not migratable in either
direction: rolling back signs everybody out, which is the honest outcome of
moving where the sessions live.

Revision ID: 0db7b78d46bc
Revises: 089fa1ec92d6
Create Date: 2026-07-26 10:59:55.827767+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0db7b78d46bc"
down_revision: str | None = "089fa1ec92d6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ACTOR_TYPE_ENUM = "actor_type"


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "is_platform_admin",
            sa.Boolean(),
            nullable=False,
            # Backfills existing rows in the same statement. Dropped immediately
            # afterwards so the application, not the database, decides the value
            # for new rows.
            server_default=sa.false(),
        ),
    )
    op.alter_column("users", "is_platform_admin", server_default=None)

    op.alter_column("users", "phone_e164", existing_type=sa.String(16), nullable=True)

    # Normalise before constraining, or the constraint fails on existing rows. A
    # collision here (two rows differing only in case) is a genuine data problem
    # that has to be resolved by hand, and the unique index will say so.
    op.execute("UPDATE users SET email = lower(email) WHERE email IS NOT NULL")

    op.create_check_constraint(
        "email_or_phone_present",
        "users",
        "email IS NOT NULL OR phone_e164 IS NOT NULL",
    )
    op.create_check_constraint(
        "email_is_lowercase",
        "users",
        "email IS NULL OR email = lower(email)",
    )

    op.drop_table("refresh_tokens")
    # The table created the type; dropping the table does not drop it.
    op.execute(f"DROP TYPE IF EXISTS {ACTOR_TYPE_ENUM}")


def downgrade() -> None:
    op.execute(f"CREATE TYPE {ACTOR_TYPE_ENUM} AS ENUM ('staff', 'customer')")
    op.create_table(
        "refresh_tokens",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("business_id", sa.UUID(), nullable=False),
        sa.Column(
            "actor",
            postgresql.ENUM("staff", "customer", name=ACTOR_TYPE_ENUM, create_type=False),
            nullable=False,
        ),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("replaced_by_id", sa.UUID(), nullable=True),
        sa.Column("user_agent", sa.String(length=400), nullable=True),
        sa.Column("client_ip", postgresql.INET(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["business_id"],
            ["businesses.id"],
            name="fk_refresh_tokens_business_id_businesses",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["replaced_by_id"],
            ["refresh_tokens.id"],
            name="fk_refresh_tokens_replaced_by_id_refresh_tokens",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_refresh_tokens_user_id_users",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_refresh_tokens"),
    )
    op.create_index("ix_refresh_tokens_token_hash", "refresh_tokens", ["token_hash"], unique=True)
    op.create_index(
        "ix_refresh_tokens_user_business", "refresh_tokens", ["user_id", "business_id"]
    )

    op.drop_constraint("ck_users_email_is_lowercase", "users", type_="check")
    op.drop_constraint("ck_users_email_or_phone_present", "users", type_="check")

    # Rows with no phone number cannot satisfy the restored NOT NULL. They are
    # email-only staff, created after the upgrade; there is no correct number to
    # invent for them, so they go rather than being given a fake one.
    op.execute("DELETE FROM users WHERE phone_e164 IS NULL")
    op.alter_column("users", "phone_e164", existing_type=sa.String(16), nullable=False)

    op.drop_column("users", "is_platform_admin")
