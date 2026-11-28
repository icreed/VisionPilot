"""camera sources: single-use publish token columns for BROWSER_CAMERA

The source_kind column is a non-native enum stored as a string, so the new kinds
(BROWSER_CAMERA, HTTP_MJPEG, HLS) need no DDL.

Revision ID: c3e5a7b9d123
Revises: b2d4f6a8c012
Create Date: 2026-09-22 09:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c3e5a7b9d123"
down_revision: str | None = "b2d4f6a8c012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "camera_sources", sa.Column("publish_token_hash", sa.String(length=64), nullable=True)
    )
    op.add_column(
        "camera_sources",
        sa.Column("publish_token_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "camera_sources",
        sa.Column("publish_token_used_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "camera_sources", sa.Column("publish_token_used_ip", sa.String(length=64), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("camera_sources", "publish_token_used_ip")
    op.drop_column("camera_sources", "publish_token_used_at")
    op.drop_column("camera_sources", "publish_token_expires_at")
    op.drop_column("camera_sources", "publish_token_hash")
