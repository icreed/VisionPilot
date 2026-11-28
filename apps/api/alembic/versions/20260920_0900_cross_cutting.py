"""cross-cutting: keyset indexes, feature flags, user suspension and lockout

Revision ID: a1c3d5e7f901
Revises: 6ee5cabe5cea
Create Date: 2026-09-20 09:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a1c3d5e7f901"
down_revision: str | None = "6ee5cabe5cea"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # ---- users: suspension and lockout
    op.add_column(
        "users", sa.Column("is_suspended", sa.Boolean(), server_default=sa.false(), nullable=False)
    )
    op.add_column("users", sa.Column("suspended_reason", sa.String(length=500), nullable=True))
    op.add_column("users", sa.Column("suspended_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "users", sa.Column("failed_login_count", sa.Integer(), server_default="0", nullable=False)
    )
    op.add_column("users", sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "organizations",
        sa.Column("plan", sa.String(length=32), server_default="free", nullable=False),
    )

    # ---- feature flags
    op.create_table(
        "feature_flags",
        sa.Column("key", sa.String(length=120), nullable=False),
        sa.Column("kind", sa.String(length=24), nullable=False),
        sa.Column("description", sa.String(length=500), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("critical", sa.Boolean(), nullable=False),
        sa.Column("rollout_percent", sa.Integer(), server_default="100", nullable=False),
        sa.Column("updated_by", sa.String(length=32), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("key"),
    )
    op.create_table(
        "feature_flag_rules",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("flag_key", sa.String(length=120), nullable=False),
        sa.Column("scope", sa.String(length=16), nullable=False),
        sa.Column("scope_ref", sa.String(length=64), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("rollout_percent", sa.Integer(), server_default="100", nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=True),
        sa.Column("updated_by", sa.String(length=32), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["flag_key"], ["feature_flags.key"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("flag_key", "scope", "scope_ref", name="uq_flag_rule_scope"),
    )
    op.create_index("ix_flag_rules_flag", "feature_flag_rules", ["flag_key"])

    # ---- composite indexes matching keyset sort orders
    op.create_index("ix_users_created_id", "users", ["created_at", "id"])
    op.create_index(
        "ix_camera_sources_org_created_id", "camera_sources", ["org_id", "created_at", "id"]
    )
    op.create_index("ix_triggers_org_created_id", "triggers", ["org_id", "created_at", "id"])
    op.create_index("ix_events_org_detected_id", "events", ["org_id", "detected_at", "id"])
    op.create_index("ix_action_deliveries_created_id", "action_deliveries", ["created_at", "id"])
    op.create_index("ix_audit_logs_created_id", "audit_logs", ["created_at", "id"])
    op.create_index("ix_audit_logs_action_created", "audit_logs", ["action", "created_at"])
    op.create_index("ix_audit_logs_actor_created", "audit_logs", ["actor_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_audit_logs_actor_created", table_name="audit_logs")
    op.drop_index("ix_audit_logs_action_created", table_name="audit_logs")
    op.drop_index("ix_audit_logs_created_id", table_name="audit_logs")
    op.drop_index("ix_action_deliveries_created_id", table_name="action_deliveries")
    op.drop_index("ix_events_org_detected_id", table_name="events")
    op.drop_index("ix_triggers_org_created_id", table_name="triggers")
    op.drop_index("ix_camera_sources_org_created_id", table_name="camera_sources")
    op.drop_index("ix_users_created_id", table_name="users")
    op.drop_index("ix_flag_rules_flag", table_name="feature_flag_rules")
    op.drop_table("feature_flag_rules")
    op.drop_table("feature_flags")
    op.drop_column("organizations", "plan")
    op.drop_column("users", "locked_until")
    op.drop_column("users", "failed_login_count")
    op.drop_column("users", "suspended_at")
    op.drop_column("users", "suspended_reason")
    op.drop_column("users", "is_suspended")
