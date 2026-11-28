"""device disconnect request version, so a newer rotation is not lost

Revision ID: a3c5e7f9b123
Revises: f2b4d6e8a012
Create Date: 2026-10-02 09:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a3c5e7f9b123"
down_revision: str | None = "f2b4d6e8a012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("devices") as batch:
        batch.add_column(
            sa.Column("mqtt_disconnect_version", sa.Integer(), server_default="0", nullable=False)
        )


def downgrade() -> None:
    with op.batch_alter_table("devices") as batch:
        batch.drop_column("mqtt_disconnect_version")
