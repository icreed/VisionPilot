"""Per-camera thresholds with history, and few-shot examples

Revision ID: d4f6b8c2e135
Revises: c3e5a7b91d24
Create Date: 2026-12-04 09:00:00.000000

Also widens the Postgres CHECK on ``model_costs.kind`` (added by f8b0d2e4a678) with ``fewshot``,
the usage kind written for prompt tokens that few-shot examples add. SQLite has no such
constraint, so nothing changes there.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "d4f6b8c2e135"
down_revision: str | None = "c3e5a7b91d24"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


#: Value sets for ``ck_model_costs_kind_values`` before and after this revision.
KINDS_BEFORE = ("detect", "pose", "vlm")
KINDS_AFTER = ("detect", "pose", "vlm", "fewshot")
KIND_CONSTRAINT = "ck_model_costs_kind_values"


def kind_statements(kinds: tuple[str, ...]) -> list[str]:
    allowed = ", ".join(f"'{k}'" for k in kinds)
    return [
        f"ALTER TABLE model_costs DROP CONSTRAINT IF EXISTS {KIND_CONSTRAINT}",
        f"ALTER TABLE model_costs ADD CONSTRAINT {KIND_CONSTRAINT} CHECK (kind IN ({allowed}))",
    ]


def _fk_org() -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE")


def _fk_source() -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(["source_id"], ["camera_sources.id"], ondelete="CASCADE")


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        for statement in kind_statements(KINDS_AFTER):
            op.execute(statement)
    op.create_table(
        "camera_thresholds",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("source_id", sa.String(length=32), nullable=False),
        sa.Column("adjustment", sa.Float(), nullable=False),
        sa.Column("override", sa.Boolean(), nullable=False),
        sa.Column("last_adjusted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        _fk_org(),
        _fk_source(),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("source_id", name="uq_camera_thresholds_source"),
    )
    op.create_index("ix_camera_thresholds_org_id", "camera_thresholds", ["org_id"])
    op.create_table(
        "camera_threshold_history",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("source_id", sa.String(length=32), nullable=False),
        sa.Column("old_adjustment", sa.Float(), nullable=False),
        sa.Column("new_adjustment", sa.Float(), nullable=False),
        sa.Column("reason", sa.String(length=16), nullable=False),
        sa.Column("true_positives", sa.Integer(), nullable=False),
        sa.Column("false_positives", sa.Integer(), nullable=False),
        sa.Column("actor_id", sa.String(length=32), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _fk_org(),
        _fk_source(),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_camera_threshold_history_org_id", "camera_threshold_history", ["org_id"])
    op.create_index(
        "ix_cth_history_source_created",
        "camera_threshold_history",
        ["source_id", "created_at", "id"],
    )
    op.create_table(
        "fewshot_examples",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("source_id", sa.String(length=32), nullable=False),
        sa.Column("event_id", sa.String(length=32), nullable=False),
        sa.Column("label", sa.String(length=16), nullable=False),
        sa.Column("frame_key", sa.String(length=500), nullable=True),
        sa.Column("description", sa.String(length=300), nullable=False),
        sa.Column("created_by", sa.String(length=32), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _fk_org(),
        _fk_source(),
        sa.ForeignKeyConstraint(["event_id"], ["events.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("source_id", "event_id", name="uq_fewshot_source_event"),
    )
    op.create_index("ix_fewshot_examples_org_id", "fewshot_examples", ["org_id"])
    op.create_index(
        "ix_fewshot_source_created", "fewshot_examples", ["source_id", "created_at", "id"]
    )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DELETE FROM model_costs WHERE kind = 'fewshot'")
        for statement in kind_statements(KINDS_BEFORE):
            op.execute(statement)
    op.drop_index("ix_fewshot_source_created", table_name="fewshot_examples")
    op.drop_index("ix_fewshot_examples_org_id", table_name="fewshot_examples")
    op.drop_table("fewshot_examples")
    op.drop_index("ix_cth_history_source_created", table_name="camera_threshold_history")
    op.drop_index("ix_camera_threshold_history_org_id", table_name="camera_threshold_history")
    op.drop_table("camera_threshold_history")
    op.drop_index("ix_camera_thresholds_org_id", table_name="camera_thresholds")
    op.drop_table("camera_thresholds")
