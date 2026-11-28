"""devices: last accepted state report timestamp and signature (replay protection)

Revision ID: a7c9e1f3b567
Revises: f6b8d0e2a456
Create Date: 2026-09-26 09:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a7c9e1f3b567"
down_revision: str | None = "f6b8d0e2a456"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("devices", sa.Column("last_report_ts", sa.BigInteger(), nullable=True))
    op.add_column("devices", sa.Column("last_report_sig", sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column("devices", "last_report_sig")
    op.drop_column("devices", "last_report_ts")
