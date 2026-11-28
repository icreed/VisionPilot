"""connector: connectors table and camera_sources.connector_id

CONNECTOR is already a valid source kind, so it needs no DDL.

Revision ID: e5a7c9d1f345
Revises: d4f6b8c0e234
Create Date: 2026-09-24 09:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision: str = "e5a7c9d1f345"
down_revision: str | None = "d4f6b8c0e234"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_STATUS = sa.Enum(
    "PENDING",
    "ACTIVE",
    "REVOKED",
    name="connector_status",
    native_enum=False,
    length=32,
)


def upgrade() -> None:
    op.create_table(
        "connectors",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("status", _STATUS, nullable=False),
        sa.Column("registration_token_hash", sa.String(length=64), nullable=True),
        sa.Column("registration_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("signing_key_encrypted", sa.String(length=400), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_heartbeat_ts", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("version", sa.String(length=40), nullable=True),
        sa.Column("queue_depth", sa.Integer(), server_default="0", nullable=False),
        sa.Column("capabilities", sa.JSON().with_variant(JSONB, "postgresql"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_connectors_org_id", "connectors", ["org_id"])
    op.create_index(
        "ix_connectors_registration_token_hash",
        "connectors",
        ["registration_token_hash"],
        unique=True,
    )
    op.create_index("ix_connectors_org_created_id", "connectors", ["org_id", "created_at", "id"])
    with op.batch_alter_table("camera_sources") as batch:
        batch.add_column(sa.Column("connector_id", sa.String(length=32), nullable=True))
        batch.create_foreign_key(
            "fk_camera_sources_connector_id",
            "connectors",
            ["connector_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch.create_index("ix_camera_sources_connector_id", ["connector_id"])


def downgrade() -> None:
    with op.batch_alter_table("camera_sources") as batch:
        batch.drop_index("ix_camera_sources_connector_id")
        batch.drop_constraint("fk_camera_sources_connector_id", type_="foreignkey")
        batch.drop_column("connector_id")
    op.drop_table("connectors")
