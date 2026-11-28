"""rules: action_trigger_id so a standalone firing can run a trigger's actions

Revision ID: d0f2b4c6e890
Revises: c9e1a3b5d789
Create Date: 2026-09-29 09:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "d0f2b4c6e890"
down_revision: str | None = "c9e1a3b5d789"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("rules") as batch:
        batch.add_column(sa.Column("action_trigger_id", sa.String(length=32), nullable=True))
        batch.create_foreign_key(
            "fk_rules_action_trigger_id",
            "triggers",
            ["action_trigger_id"],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    with op.batch_alter_table("rules") as batch:
        batch.drop_constraint("fk_rules_action_trigger_id", type_="foreignkey")
        batch.drop_column("action_trigger_id")
