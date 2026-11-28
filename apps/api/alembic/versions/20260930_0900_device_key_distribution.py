"""connector device key distribution: key versions, rotation overlap, request counter

Revision ID: e1a3c5d7f901
Revises: d0f2b4c6e890
Create Date: 2026-09-30 09:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "e1a3c5d7f901"
down_revision: str | None = "d0f2b4c6e890"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "connectors",
        sa.Column("last_keys_ts", sa.BigInteger(), server_default="0", nullable=False),
    )
    with op.batch_alter_table("devices") as batch:
        batch.add_column(sa.Column("key_version", sa.Integer(), server_default="1", nullable=False))
        batch.add_column(
            sa.Column("previous_signing_key_encrypted", sa.String(length=400), nullable=True)
        )
        batch.add_column(
            sa.Column("previous_key_expires_at", sa.DateTime(timezone=True), nullable=True)
        )


def downgrade() -> None:
    with op.batch_alter_table("devices") as batch:
        batch.drop_column("previous_key_expires_at")
        batch.drop_column("previous_signing_key_encrypted")
        batch.drop_column("key_version")
    op.drop_column("connectors", "last_keys_ts")
