"""Natural-language drafts and event embeddings

Revision ID: e5a7c9d1f246
Revises: d4f6b8c2e135
Create Date: 2026-12-05 09:00:00.000000

``event_embeddings.vector`` is JSON on every database. On PostgreSQL this revision also enables
the pgvector extension, adds a ``vec vector(256)`` column and an HNSW cosine index. That branch
needs a server with pgvector installed and cannot run on SQLite; see docs/VERIFICATION.md for the
commands that check it. The application reads ``vector`` only, so search works either way.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "e5a7c9d1f246"
down_revision: str | None = "d4f6b8c2e135"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

VECTOR_DIM = 256
JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def _fk_org() -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE")


def upgrade() -> None:
    op.create_table(
        "nl_drafts",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("created_by", sa.String(length=32), nullable=True),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("text", sa.String(length=600), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("payload", JSON_TYPE, nullable=False),
        sa.Column("warnings", JSON_TYPE, nullable=False),
        sa.Column("needs_physical_confirm", sa.Boolean(), nullable=False),
        sa.Column("result_id", sa.String(length=32), nullable=True),
        sa.Column("activated_by", sa.String(length=32), nullable=True),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _fk_org(),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_nl_drafts_org_id", "nl_drafts", ["org_id"])
    op.create_index("ix_nl_drafts_org_created", "nl_drafts", ["org_id", "created_at", "id"])
    op.create_table(
        "event_embeddings",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("event_id", sa.String(length=32), nullable=False),
        sa.Column("source_id", sa.String(length=32), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("model", sa.String(length=64), nullable=False),
        sa.Column("dim", sa.Integer(), nullable=False),
        sa.Column("vector", JSON_TYPE, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _fk_org(),
        sa.ForeignKeyConstraint(["event_id"], ["events.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["source_id"], ["camera_sources.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("event_id", name="uq_event_embeddings_event"),
    )
    op.create_index(
        "ix_event_embeddings_org_created", "event_embeddings", ["org_id", "created_at", "id"]
    )
    if op.get_bind().dialect.name == "postgresql":
        op.execute("CREATE EXTENSION IF NOT EXISTS vector")
        op.execute(f"ALTER TABLE event_embeddings ADD COLUMN vec vector({VECTOR_DIM})")
        op.execute(
            "CREATE INDEX ix_event_embeddings_vec ON event_embeddings "
            "USING hnsw (vec vector_cosine_ops)"
        )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP INDEX IF EXISTS ix_event_embeddings_vec")
        op.execute("ALTER TABLE event_embeddings DROP COLUMN IF EXISTS vec")
    op.drop_index("ix_event_embeddings_org_created", table_name="event_embeddings")
    op.drop_table("event_embeddings")
    op.drop_index("ix_nl_drafts_org_created", table_name="nl_drafts")
    op.drop_index("ix_nl_drafts_org_id", table_name="nl_drafts")
    op.drop_table("nl_drafts")
