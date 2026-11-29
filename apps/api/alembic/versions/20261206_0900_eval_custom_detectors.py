"""Evaluation harness and custom detectors

Revision ID: f6b8d0e2a357
Revises: e5a7c9d1f246
Create Date: 2026-12-06 09:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "f6b8d0e2a357"
down_revision: str | None = "e5a7c9d1f246"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def _fk_org() -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE")


def upgrade() -> None:
    op.create_table(
        "eval_sets",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("preset_id", sa.String(length=64), nullable=False),
        sa.Column("created_by", sa.String(length=32), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _fk_org(),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_eval_sets_org_created", "eval_sets", ["org_id", "created_at", "id"])
    op.create_table(
        "eval_items",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("set_id", sa.String(length=32), nullable=False),
        sa.Column("description", sa.String(length=240), nullable=False),
        sa.Column("expected", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _fk_org(),
        sa.ForeignKeyConstraint(["set_id"], ["eval_sets.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_eval_items_org_id", "eval_items", ["org_id"])
    op.create_index("ix_eval_items_set_created", "eval_items", ["set_id", "created_at", "id"])
    op.create_table(
        "custom_detectors",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("prompt", sa.String(length=400), nullable=False),
        sa.Column("threshold", sa.Float(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("last_run_id", sa.String(length=32), nullable=True),
        sa.Column("created_by", sa.String(length=32), nullable=True),
        sa.Column("published_by", sa.String(length=32), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _fk_org(),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_custom_detectors_org_created", "custom_detectors", ["org_id", "created_at", "id"]
    )
    op.create_table(
        "detector_examples",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("detector_id", sa.String(length=32), nullable=False),
        sa.Column("label", sa.String(length=8), nullable=False),
        sa.Column("description", sa.String(length=240), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _fk_org(),
        sa.ForeignKeyConstraint(["detector_id"], ["custom_detectors.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_detector_examples_org_id", "detector_examples", ["org_id"])
    op.create_index(
        "ix_detector_examples_det_created",
        "detector_examples",
        ["detector_id", "created_at", "id"],
    )
    op.create_table(
        "eval_runs",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("set_id", sa.String(length=32), nullable=False),
        sa.Column("detector_id", sa.String(length=32), nullable=True),
        sa.Column("detector_revision", sa.Integer(), nullable=True),
        sa.Column("preset_id", sa.String(length=64), nullable=False),
        sa.Column("prompt", sa.String(length=400), nullable=False),
        sa.Column("threshold", sa.Float(), nullable=False),
        sa.Column("judge", sa.String(length=32), nullable=False),
        sa.Column("metrics", JSON_TYPE, nullable=False),
        sa.Column("passed", sa.Boolean(), nullable=False),
        sa.Column("created_by", sa.String(length=32), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _fk_org(),
        sa.ForeignKeyConstraint(["set_id"], ["eval_sets.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["detector_id"], ["custom_detectors.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_eval_runs_org_created", "eval_runs", ["org_id", "created_at", "id"])


def downgrade() -> None:
    op.drop_index("ix_eval_runs_org_created", table_name="eval_runs")
    op.drop_table("eval_runs")
    op.drop_index("ix_detector_examples_det_created", table_name="detector_examples")
    op.drop_index("ix_detector_examples_org_id", table_name="detector_examples")
    op.drop_table("detector_examples")
    op.drop_index("ix_custom_detectors_org_created", table_name="custom_detectors")
    op.drop_table("custom_detectors")
    op.drop_index("ix_eval_items_set_created", table_name="eval_items")
    op.drop_index("ix_eval_items_org_id", table_name="eval_items")
    op.drop_table("eval_items")
    op.drop_index("ix_eval_sets_org_created", table_name="eval_sets")
    op.drop_table("eval_sets")
