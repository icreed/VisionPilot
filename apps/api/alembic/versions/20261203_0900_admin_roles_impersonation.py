"""Refresh token families, audit request id, impersonation sessions

Revision ID: c3e5a7b91d24
Revises: b2d4f6a81c03
Create Date: 2026-12-03 09:00:00.000000

The platform_role column is a plain VARCHAR(32) (no CHECK, see _enum in models.py), so the new
SUPPORT and BILLING values need no schema change.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c3e5a7b91d24"
down_revision: str | None = "b2d4f6a81c03"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("refresh_tokens", sa.Column("family_id", sa.String(length=32), nullable=True))
    op.create_index("ix_refresh_tokens_family_id", "refresh_tokens", ["family_id"])
    op.add_column("audit_logs", sa.Column("request_id", sa.String(length=64), nullable=True))
    op.create_table(
        "impersonation_sessions",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("actor_id", sa.String(length=32), nullable=False),
        sa.Column("subject_id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=False),
        sa.Column("ticket", sa.String(length=100), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["actor_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["subject_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_impersonation_actor_created", "impersonation_sessions", ["actor_id", "created_at"]
    )
    op.create_index(
        "ix_impersonation_subject_created", "impersonation_sessions", ["subject_id", "created_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_impersonation_subject_created", table_name="impersonation_sessions")
    op.drop_index("ix_impersonation_actor_created", table_name="impersonation_sessions")
    op.drop_table("impersonation_sessions")
    with op.batch_alter_table("audit_logs") as batch:
        batch.drop_column("request_id")
    op.drop_index("ix_refresh_tokens_family_id", table_name="refresh_tokens")
    with op.batch_alter_table("refresh_tokens") as batch:
        batch.drop_column("family_id")
