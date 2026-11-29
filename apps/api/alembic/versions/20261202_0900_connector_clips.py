"""Connector clips linked to events, connector ONVIF discovery

Revision ID: b2d4f6a81c03
Revises: a1c3e5f70912
Create Date: 2026-12-02 09:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b2d4f6a81c03"
down_revision: str | None = "a1c3e5f70912"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _json() -> sa.types.TypeEngine:
    from sqlalchemy.dialects.postgresql import JSONB

    return sa.JSON().with_variant(JSONB, "postgresql")


def upgrade() -> None:
    for column in ("last_discovery_poll_ts", "last_discovery_ts"):
        op.add_column(
            "connectors",
            sa.Column(column, sa.BigInteger(), server_default="0", nullable=False),
        )
    op.create_table(
        "connector_discoveries",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("connector_id", sa.String(length=32), nullable=False),
        sa.Column("requested_by_id", sa.String(length=32), nullable=True),
        sa.Column("status", sa.String(length=12), server_default="pending", nullable=False),
        sa.Column("listen_seconds", sa.Integer(), server_default="3", nullable=False),
        sa.Column("results", _json(), nullable=False),
        sa.Column("result_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["connector_id"], ["connectors.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["requested_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_connector_discoveries_org_created_id",
        "connector_discoveries",
        ["org_id", "created_at", "id"],
    )
    op.create_index(
        "ix_connector_discoveries_connector_status",
        "connector_discoveries",
        ["connector_id", "status"],
    )
    op.create_table(
        "connector_clips",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("source_id", sa.String(length=32), nullable=False),
        sa.Column("connector_id", sa.String(length=32), nullable=True),
        sa.Column("event_id", sa.String(length=32), nullable=True),
        sa.Column("storage_key", sa.String(length=500), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("mime_type", sa.String(length=64), server_default="video/mp4", nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["source_id"], ["camera_sources.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["connector_id"], ["connectors.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["event_id"], ["events.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_connector_clips_org_created_id", "connector_clips", ["org_id", "created_at", "id"]
    )
    op.create_index("ix_connector_clips_event", "connector_clips", ["event_id"])
    op.create_index("ix_connector_clips_expires", "connector_clips", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_connector_discoveries_connector_status", table_name="connector_discoveries")
    op.drop_index("ix_connector_discoveries_org_created_id", table_name="connector_discoveries")
    op.drop_table("connector_discoveries")
    with op.batch_alter_table("connectors") as batch:
        batch.drop_column("last_discovery_ts")
        batch.drop_column("last_discovery_poll_ts")
    op.drop_index("ix_connector_clips_expires", table_name="connector_clips")
    op.drop_index("ix_connector_clips_event", table_name="connector_clips")
    op.drop_index("ix_connector_clips_org_created_id", table_name="connector_clips")
    op.drop_table("connector_clips")
