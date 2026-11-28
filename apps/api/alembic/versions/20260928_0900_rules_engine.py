"""rules engine: sensor inputs and history, arming, arming schedules, rules, rule firings

Revision ID: c9e1a3b5d789
Revises: b8d0f2a4c678
Create Date: 2026-09-28 09:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c9e1a3b5d789"
down_revision: str | None = "b8d0f2a4c678"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MODES = ("HOME", "AWAY", "NIGHT")


def _enum(name: str, *values: str) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, length=32)


def _json() -> sa.types.TypeEngine:
    from sqlalchemy.dialects.postgresql import JSONB

    return sa.JSON().with_variant(JSONB, "postgresql")


def upgrade() -> None:
    op.create_table(
        "sensor_inputs",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("device_id", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=40), nullable=False),
        sa.Column("kind", _enum("sensor_kind", "CONTACT", "MOTION", "SMOKE"), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("last_changed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_active_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("arming_mode_on_active", _enum("sensor_arming_mode", *MODES), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["device_id"], ["devices.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("device_id", "name", name="uq_sensor_inputs_device_name"),
    )
    op.create_index(
        "ix_sensor_inputs_org_created_id", "sensor_inputs", ["org_id", "created_at", "id"]
    )

    op.create_table(
        "sensor_history",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("sensor_id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["sensor_id"], ["sensor_inputs.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_sensor_history_sensor_at_id", "sensor_history", ["sensor_id", "at", "id"])
    op.create_index("ix_sensor_history_org_at_id", "sensor_history", ["org_id", "at", "id"])
    op.create_index("ix_sensor_history_at", "sensor_history", ["at"])

    op.create_table(
        "arming_states",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("mode", _enum("arming_mode", *MODES), nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "changed_by_source",
            _enum("arming_source", "APP", "SCHEDULE", "DEVICE"),
            nullable=False,
        ),
        sa.Column("changed_by_id", sa.String(length=32), nullable=True),
        sa.Column("last_schedule_id", sa.String(length=32), nullable=True),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("org_id"),
    )

    op.create_table(
        "arming_schedules",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("mode", _enum("arming_schedule_mode", *MODES), nullable=False),
        sa.Column("schedule", _json(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_arming_schedules_org_created_id", "arming_schedules", ["org_id", "created_at", "id"]
    )

    op.create_table(
        "rules",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("trigger_id", sa.String(length=32), nullable=True),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("expression", sa.String(length=500), nullable=False),
        sa.Column("modes", _json(), nullable=False),
        sa.Column("schedule", _json(), nullable=True),
        sa.Column("confidence_boost", sa.Float(), nullable=False),
        sa.Column("cooldown_seconds", sa.Integer(), nullable=False),
        sa.Column("last_fired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_result", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["trigger_id"], ["triggers.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_rules_org_created_id", "rules", ["org_id", "created_at", "id"])
    op.create_index("ix_rules_trigger_enabled", "rules", ["trigger_id", "enabled"])
    op.create_index("ix_rules_enabled_org", "rules", ["enabled", "org_id"])

    op.create_table(
        "rule_firings",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("rule_id", sa.String(length=32), nullable=False),
        sa.Column("fired_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("arming_mode", sa.String(length=16), nullable=False),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["rule_id"], ["rules.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_rule_firings_org_fired_id", "rule_firings", ["org_id", "fired_at", "id"])
    op.create_index("ix_rule_firings_rule_fired_id", "rule_firings", ["rule_id", "fired_at", "id"])


def downgrade() -> None:
    op.drop_table("rule_firings")
    op.drop_table("rules")
    op.drop_table("arming_schedules")
    op.drop_table("arming_states")
    op.drop_table("sensor_history")
    op.drop_table("sensor_inputs")
