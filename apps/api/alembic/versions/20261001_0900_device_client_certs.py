"""device client certificates (fingerprint only) and pending live disconnect

Revision ID: f2b4d6e8a012
Revises: e1a3c5d7f901
Create Date: 2026-10-01 09:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision: str = "f2b4d6e8a012"
down_revision: str | None = "e1a3c5d7f901"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSON_TYPE = sa.JSON().with_variant(JSONB, "postgresql")


def upgrade() -> None:
    with op.batch_alter_table("devices") as batch:
        batch.add_column(sa.Column("mqtt_cert_fingerprint", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("mqtt_cert_serial", sa.String(length=48), nullable=True))
        batch.add_column(
            sa.Column("mqtt_cert_expires_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch.add_column(
            sa.Column(
                "mqtt_revoked_cert_serials",
                JSON_TYPE,
                server_default=sa.text("'[]'"),
                nullable=False,
            )
        )
        batch.add_column(
            sa.Column(
                "mqtt_disconnect_pending",
                sa.Boolean(),
                server_default=sa.false(),
                nullable=False,
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("devices") as batch:
        batch.drop_column("mqtt_disconnect_pending")
        batch.drop_column("mqtt_revoked_cert_serials")
        batch.drop_column("mqtt_cert_expires_at")
        batch.drop_column("mqtt_cert_serial")
        batch.drop_column("mqtt_cert_fingerprint")
