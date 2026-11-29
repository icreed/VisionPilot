"""Per-org AI disable switch and monthly spend cap

Revision ID: b8d0f2a4c579
Revises: a7c9e1f3b468
Create Date: 2026-12-08 09:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b8d0f2a4c579"
down_revision: str | None = "a7c9e1f3b468"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("organizations") as batch:
        batch.add_column(
            sa.Column("ai_disabled", sa.Boolean(), server_default=sa.false(), nullable=False)
        )
        batch.add_column(sa.Column("ai_spend_cap_micros", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("organizations") as batch:
        batch.drop_column("ai_spend_cap_micros")
        batch.drop_column("ai_disabled")
