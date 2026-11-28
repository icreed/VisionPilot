"""connector command channel: queued commands, replay counters, devices.connector_id

Revision ID: b8d0f2a4c678
Revises: a7c9e1f3b567
Create Date: 2026-09-27 09:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b8d0f2a4c678"
down_revision: str | None = "a7c9e1f3b567"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "connectors",
        sa.Column("last_poll_ts", sa.BigInteger(), server_default="0", nullable=False),
    )
    op.add_column(
        "connectors",
        sa.Column("last_state_ts", sa.BigInteger(), server_default="0", nullable=False),
    )
    with op.batch_alter_table("devices") as batch:
        batch.add_column(sa.Column("connector_id", sa.String(length=32), nullable=True))
        batch.create_foreign_key(
            "fk_devices_connector_id", "connectors", ["connector_id"], ["id"], ondelete="SET NULL"
        )
        batch.create_index("ix_devices_connector_id", ["connector_id"])
    op.create_table(
        "connector_commands",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("connector_id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("device_id", sa.String(length=32), nullable=False),
        sa.Column("command_id", sa.String(length=64), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["connector_id"], ["connectors.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["device_id"], ["devices.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("command_id"),
    )
    op.create_index(
        "ix_connector_commands_pending",
        "connector_commands",
        ["connector_id", "delivered_at", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_connector_commands_pending", table_name="connector_commands")
    op.drop_table("connector_commands")
    with op.batch_alter_table("devices") as batch:
        batch.drop_index("ix_devices_connector_id")
        batch.drop_constraint("fk_devices_connector_id", type_="foreignkey")
        batch.drop_column("connector_id")
    op.drop_column("connectors", "last_state_ts")
    op.drop_column("connectors", "last_poll_ts")
