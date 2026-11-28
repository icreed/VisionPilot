"""device platform: device credentials and safety fields, commands, state history

Revision ID: b2d4f6a8c012
Revises: a1c3d5e7f901
Create Date: 2026-09-21 09:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b2d4f6a8c012"
down_revision: str | None = "a1c3d5e7f901"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KIND = sa.Enum(
    "RELAY",
    "SHELLY",
    "TASMOTA",
    "HOME_ASSISTANT",
    "WEBHOOK",
    name="device_kind",
    native_enum=False,
    length=32,
)
_COMMAND_STATUS = sa.Enum(
    "PENDING",
    "SENT",
    "ACKED",
    "FAILED",
    "EXPIRED",
    name="command_status",
    native_enum=False,
    length=32,
)


def upgrade() -> None:
    op.add_column("devices", sa.Column("kind", _KIND, server_default="RELAY", nullable=False))
    op.add_column("devices", sa.Column("firmware_version", sa.String(length=40), nullable=True))
    op.add_column(
        "devices",
        sa.Column("fail_safe_configured", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.add_column(
        "devices",
        sa.Column("max_on_seconds", sa.Integer(), server_default="300", nullable=False),
    )
    op.add_column("devices", sa.Column("mqtt_password_hash", sa.String(length=200), nullable=True))
    op.add_column(
        "devices", sa.Column("signing_key_encrypted", sa.String(length=400), nullable=True)
    )
    op.add_column("devices", sa.Column("secret_encrypted", sa.String(length=1000), nullable=True))
    op.add_column(
        "devices", sa.Column("provisioning_token_hash", sa.String(length=64), nullable=True)
    )
    op.add_column(
        "devices", sa.Column("provisioning_expires_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("devices", sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("devices", sa.Column("last_state_on", sa.Boolean(), nullable=True))
    op.add_column("devices", sa.Column("last_power_w", sa.Float(), nullable=True))
    op.add_column("devices", sa.Column("last_state_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index(
        "ix_devices_provisioning_token_hash",
        "devices",
        ["provisioning_token_hash"],
        unique=True,
    )
    op.create_index("ix_devices_org_created_id", "devices", ["org_id", "created_at", "id"])
    op.create_index("ix_devices_status_seen", "devices", ["status", "last_seen_at"])

    op.create_table(
        "device_commands",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("device_id", sa.String(length=32), nullable=False),
        sa.Column("command_id", sa.String(length=64), nullable=False),
        sa.Column("desired_state", sa.Boolean(), nullable=False),
        sa.Column("duration_s", sa.Integer(), nullable=True),
        sa.Column("status", _COMMAND_STATUS, nullable=False),
        sa.Column("nonce", sa.String(length=64), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("event_id", sa.String(length=32), nullable=True),
        sa.Column("actor_id", sa.String(length=32), nullable=True),
        sa.Column("acked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error", sa.String(length=500), nullable=True),
        sa.Column("revert_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["device_id"], ["devices.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["event_id"], ["events.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("command_id"),
    )
    op.create_index(
        "ix_device_commands_org_created_id", "device_commands", ["org_id", "created_at", "id"]
    )
    op.create_index(
        "ix_device_commands_device_created_id",
        "device_commands",
        ["device_id", "created_at", "id"],
    )
    op.create_index(
        "ix_device_commands_status_expires", "device_commands", ["status", "expires_at"]
    )
    op.create_index("ix_device_commands_revert", "device_commands", ["revert_at"])

    op.create_table(
        "device_state_log",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("device_id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("reported_state", sa.Boolean(), nullable=True),
        sa.Column("online", sa.Boolean(), nullable=False),
        sa.Column("power_w", sa.Float(), nullable=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["device_id"], ["devices.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_device_state_log_device_at_id", "device_state_log", ["device_id", "at", "id"]
    )


def downgrade() -> None:
    op.drop_index("ix_device_state_log_device_at_id", table_name="device_state_log")
    op.drop_table("device_state_log")
    op.drop_index("ix_device_commands_revert", table_name="device_commands")
    op.drop_index("ix_device_commands_status_expires", table_name="device_commands")
    op.drop_index("ix_device_commands_device_created_id", table_name="device_commands")
    op.drop_index("ix_device_commands_org_created_id", table_name="device_commands")
    op.drop_table("device_commands")
    op.drop_index("ix_devices_status_seen", table_name="devices")
    op.drop_index("ix_devices_org_created_id", table_name="devices")
    op.drop_index("ix_devices_provisioning_token_hash", table_name="devices")
    for column in (
        "last_state_at",
        "last_power_w",
        "last_state_on",
        "revoked_at",
        "provisioning_expires_at",
        "provisioning_token_hash",
        "secret_encrypted",
        "signing_key_encrypted",
        "mqtt_password_hash",
        "max_on_seconds",
        "fail_safe_configured",
        "firmware_version",
        "kind",
    ):
        op.drop_column("devices", column)
