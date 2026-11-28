"""voice_quota_counters: atomic hourly and monthly voice call caps

Revision ID: f6b8d0e2a456
Revises: e5a7c9d1f345
Create Date: 2026-09-25 09:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "f6b8d0e2a456"
down_revision: str | None = "e5a7c9d1f345"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "voice_quota_counters",
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("bucket", sa.String(length=16), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("org_id", "bucket"),
    )


def downgrade() -> None:
    op.drop_table("voice_quota_counters")
