"""Ed25519 command keys, device key rotation state, firmware releases

Revision ID: a1c3e5f70912
Revises: f8b0d2e4a678
Create Date: 2026-12-01 09:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a1c3e5f70912"
down_revision: str | None = "f8b0d2e4a678"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _json() -> sa.types.TypeEngine:
    from sqlalchemy.dialects.postgresql import JSONB

    return sa.JSON().with_variant(JSONB, "postgresql")


DEVICE_COLUMNS = (
    "signing_key_id",
    "previous_signing_key_id",
    "pending_signing_key_encrypted",
    "pending_signing_key_id",
    "command_alg",
    "command_key_id",
    "command_public_key",
    "command_private_encrypted",
    "retired_command_key_ids",
    "pending_command_key_id",
    "pending_command_public_key",
    "pending_command_private_encrypted",
    "pending_rotation_command_id",
    "pending_rotation_at",
    "ota_pinned_release_id",
)


def upgrade() -> None:
    op.create_table(
        "firmware_releases",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("version_code", sa.BigInteger(), nullable=False),
        sa.Column("version", sa.String(length=40), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("rollback_counter", sa.Integer(), server_default="0", nullable=False),
        sa.Column("min_version_code", sa.Integer(), server_default="0", nullable=False),
        sa.Column("rollout_pct", sa.Integer(), server_default="100", nullable=False),
        sa.Column("key_id", sa.String(length=32), nullable=False),
        sa.Column("manifest_text", sa.Text(), nullable=False),
        sa.Column("signature", sa.String(length=128), nullable=False),
        sa.Column("image_url", sa.String(length=500), nullable=True),
        sa.Column("status", sa.String(length=12), server_default="active", nullable=False),
        sa.Column("rollback_of_id", sa.String(length=32), nullable=True),
        sa.Column("created_by_id", sa.String(length=32), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("version_code"),
    )
    op.create_index("ix_firmware_releases_created_id", "firmware_releases", ["created_at", "id"])

    with op.batch_alter_table("devices") as batch:
        batch.add_column(sa.Column("signing_key_id", sa.String(length=32), nullable=True))
        batch.add_column(sa.Column("previous_signing_key_id", sa.String(length=32), nullable=True))
        batch.add_column(
            sa.Column("pending_signing_key_encrypted", sa.String(length=400), nullable=True)
        )
        batch.add_column(sa.Column("pending_signing_key_id", sa.String(length=32), nullable=True))
        batch.add_column(
            sa.Column(
                "command_alg",
                sa.String(length=20),
                server_default="hmac-sha256",
                nullable=False,
            )
        )
        batch.add_column(sa.Column("command_key_id", sa.String(length=32), nullable=True))
        batch.add_column(sa.Column("command_public_key", sa.String(length=64), nullable=True))
        batch.add_column(
            sa.Column("command_private_encrypted", sa.String(length=400), nullable=True)
        )
        batch.add_column(
            sa.Column("retired_command_key_ids", _json(), server_default="[]", nullable=False)
        )
        batch.add_column(sa.Column("pending_command_key_id", sa.String(length=32), nullable=True))
        batch.add_column(
            sa.Column("pending_command_public_key", sa.String(length=64), nullable=True)
        )
        batch.add_column(
            sa.Column("pending_command_private_encrypted", sa.String(length=400), nullable=True)
        )
        batch.add_column(
            sa.Column("pending_rotation_command_id", sa.String(length=64), nullable=True)
        )
        batch.add_column(
            sa.Column("pending_rotation_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch.add_column(sa.Column("ota_pinned_release_id", sa.String(length=32), nullable=True))
        batch.create_foreign_key(
            "fk_devices_ota_pinned_release",
            "firmware_releases",
            ["ota_pinned_release_id"],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    with op.batch_alter_table("devices") as batch:
        batch.drop_constraint("fk_devices_ota_pinned_release", type_="foreignkey")
        for column in reversed(DEVICE_COLUMNS):
            batch.drop_column(column)
    op.drop_index("ix_firmware_releases_created_id", table_name="firmware_releases")
    op.drop_table("firmware_releases")
