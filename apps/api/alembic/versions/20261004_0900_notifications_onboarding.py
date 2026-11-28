"""notifications and onboarding: prefs, on-call, held alerts, camera alerts and health columns

Revision ID: c5e7a9b1d345
Revises: b4d6f8a0c234
Create Date: 2026-10-04 09:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c5e7a9b1d345"
down_revision: str | None = "b4d6f8a0c234"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _enum(name: str, *values: str) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, length=32)


def _json() -> sa.types.TypeEngine:
    from sqlalchemy.dialects.postgresql import JSONB

    return sa.JSON().with_variant(JSONB, "postgresql")


SEVERITY = ("INFO", "WARNING", "CRITICAL")
CHANNEL = ("EMAIL", "SMS", "VOICE", "PUSH")


def _stamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    ]


def upgrade() -> None:
    op.create_index("ix_users_org_phone", "users", ["org_id", "phone_e164"])

    with op.batch_alter_table("camera_sources") as batch:
        batch.add_column(sa.Column("offline_alerted_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("tamper_active", _json(), nullable=False, server_default="[]"))
    op.create_index(
        "ix_camera_sources_liveness", "camera_sources", ["offline_alerted_at", "last_frame_at"]
    )

    op.create_table(
        "notification_prefs",
        sa.Column("user_id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("quiet_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("quiet_start", sa.String(length=5), nullable=False),
        sa.Column("quiet_end", sa.String(length=5), nullable=False),
        sa.Column("quiet_tz", sa.String(length=64), nullable=False),
        sa.Column("critical_bypass", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("quiet_mode", sa.String(length=8), nullable=False),
        sa.Column("channels", _json(), nullable=False),
        *_stamps(),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
    )
    op.create_index("ix_notification_prefs_org", "notification_prefs", ["org_id"])

    op.create_table(
        "oncall_schedules",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("timezone", sa.String(length=64), nullable=False),
        sa.Column("escalate_after_seconds", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        *_stamps(),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_oncall_schedules_org_created_id", "oncall_schedules", ["org_id", "created_at", "id"]
    )

    op.create_table(
        "oncall_shifts",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("schedule_id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("user_id", sa.String(length=32), nullable=False),
        sa.Column("tier", sa.Integer(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        *_stamps(),
        sa.ForeignKeyConstraint(["schedule_id"], ["oncall_schedules.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_oncall_shifts_schedule_range", "oncall_shifts", ["schedule_id", "starts_at", "ends_at"]
    )
    op.create_index(
        "ix_oncall_shifts_schedule_created_id",
        "oncall_shifts",
        ["schedule_id", "created_at", "id"],
    )
    op.create_index("ix_oncall_shifts_user", "oncall_shifts", ["user_id"])

    op.create_table(
        "oncall_pages",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("schedule_id", sa.String(length=32), nullable=False),
        sa.Column("source_id", sa.String(length=32), nullable=True),
        sa.Column("severity", _enum("alert_severity", *SEVERITY), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("body", sa.String(length=500), nullable=False),
        sa.Column("url", sa.String(length=500), nullable=True),
        sa.Column("status", _enum("page_status", "OPEN", "ACKED", "EXHAUSTED"), nullable=False),
        sa.Column("tier", sa.Integer(), nullable=False),
        sa.Column("notified_user_ids", _json(), nullable=False),
        sa.Column("next_escalation_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("escalation_count", sa.Integer(), nullable=False),
        sa.Column("acked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("acked_by_id", sa.String(length=32), nullable=True),
        *_stamps(),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["schedule_id"], ["oncall_schedules.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["source_id"], ["camera_sources.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["acked_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_oncall_pages_due", "oncall_pages", ["status", "next_escalation_at"])
    op.create_index(
        "ix_oncall_pages_org_created_id", "oncall_pages", ["org_id", "created_at", "id"]
    )

    op.create_table(
        "held_notifications",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("user_id", sa.String(length=32), nullable=False),
        sa.Column("severity", _enum("alert_severity", *SEVERITY), nullable=False),
        sa.Column("channel", _enum("notification_channel", *CHANNEL), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("body", sa.String(length=500), nullable=False),
        sa.Column("url", sa.String(length=500), nullable=True),
        sa.Column("release_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", _enum("held_status", "HELD", "SENT", "DROPPED"), nullable=False),
        *_stamps(),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_held_notifications_due", "held_notifications", ["status", "release_at"])
    op.create_index(
        "ix_held_notifications_user_created_id",
        "held_notifications",
        ["user_id", "created_at", "id"],
    )

    op.create_table(
        "camera_alerts",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("source_id", sa.String(length=32), nullable=False),
        sa.Column(
            "kind",
            _enum(
                "camera_alert_kind",
                "OFFLINE",
                "RECOVERED",
                "BLOCKED_LENS",
                "MOVED",
                "TAMPER_CLEARED",
            ),
            nullable=False,
        ),
        sa.Column("severity", _enum("alert_severity", *SEVERITY), nullable=False),
        sa.Column("summary", sa.String(length=300), nullable=False),
        sa.Column("detail", _json(), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        *_stamps(),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["source_id"], ["camera_sources.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_camera_alerts_org_created_id", "camera_alerts", ["org_id", "created_at", "id"]
    )
    op.create_index(
        "ix_camera_alerts_source_open", "camera_alerts", ["source_id", "kind", "resolved_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_camera_alerts_source_open", table_name="camera_alerts")
    op.drop_index("ix_camera_alerts_org_created_id", table_name="camera_alerts")
    op.drop_table("camera_alerts")
    op.drop_index("ix_held_notifications_user_created_id", table_name="held_notifications")
    op.drop_index("ix_held_notifications_due", table_name="held_notifications")
    op.drop_table("held_notifications")
    op.drop_index("ix_oncall_pages_org_created_id", table_name="oncall_pages")
    op.drop_index("ix_oncall_pages_due", table_name="oncall_pages")
    op.drop_table("oncall_pages")
    op.drop_index("ix_oncall_shifts_user", table_name="oncall_shifts")
    op.drop_index("ix_oncall_shifts_schedule_created_id", table_name="oncall_shifts")
    op.drop_index("ix_oncall_shifts_schedule_range", table_name="oncall_shifts")
    op.drop_table("oncall_shifts")
    op.drop_index("ix_oncall_schedules_org_created_id", table_name="oncall_schedules")
    op.drop_table("oncall_schedules")
    op.drop_index("ix_notification_prefs_org", table_name="notification_prefs")
    op.drop_table("notification_prefs")
    op.drop_index("ix_camera_sources_liveness", table_name="camera_sources")
    with op.batch_alter_table("camera_sources") as batch:
        batch.drop_column("tamper_active")
        batch.drop_column("offline_alerted_at")
    op.drop_index("ix_users_org_phone", table_name="users")
