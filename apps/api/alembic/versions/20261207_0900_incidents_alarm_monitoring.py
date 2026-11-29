"""Incidents, incident timelines and alarm-monitoring forwarding

Revision ID: a7c9e1f3b468
Revises: f6b8d0e2a357
Create Date: 2026-12-07 09:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "a7c9e1f3b468"
down_revision: str | None = "f6b8d0e2a357"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def _fk_org() -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE")


def upgrade() -> None:
    op.create_table(
        "incidents",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("title", sa.String(length=120), nullable=False),
        sa.Column("status", sa.String(length=12), nullable=False),
        sa.Column("created_by", sa.String(length=32), nullable=True),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("summary", sa.String(length=1200), nullable=True),
        sa.Column("summary_status", sa.String(length=12), nullable=False),
        sa.Column("summary_provider", sa.String(length=32), nullable=True),
        sa.Column("summary_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("summary_decided_by", sa.String(length=32), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _fk_org(),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_incidents_org_opened", "incidents", ["org_id", "opened_at", "id"])
    op.create_table(
        "incident_events",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("incident_id", sa.String(length=32), nullable=False),
        sa.Column("event_id", sa.String(length=32), nullable=False),
        sa.Column("added_by", sa.String(length=32), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _fk_org(),
        sa.ForeignKeyConstraint(["incident_id"], ["incidents.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["event_id"], ["events.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("incident_id", "event_id", name="uq_incident_events"),
    )
    op.create_index("ix_incident_events_org_event", "incident_events", ["org_id", "event_id"])
    op.create_table(
        "monitoring_integrations",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("format", sa.String(length=16), nullable=False),
        sa.Column("url", sa.String(length=500), nullable=False),
        sa.Column("secret_encrypted", sa.Text(), nullable=False),
        sa.Column("account", sa.String(length=16), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False),
        sa.Column("disabled_reason", sa.String(length=200), nullable=True),
        sa.Column("created_by", sa.String(length=32), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        _fk_org(),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_monitoring_integrations_org",
        "monitoring_integrations",
        ["org_id", "created_at", "id"],
    )
    op.create_table(
        "monitoring_forwards",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("integration_id", sa.String(length=32), nullable=False),
        sa.Column("event_id", sa.String(length=32), nullable=False),
        sa.Column("incident_id", sa.String(length=32), nullable=True),
        sa.Column("status", sa.String(length=12), nullable=False),
        sa.Column("payload", JSON_TYPE, nullable=False),
        sa.Column("verified_via", sa.String(length=16), nullable=False),
        sa.Column("requested_by", sa.String(length=32), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_status_code", sa.Integer(), nullable=True),
        sa.Column("last_error", sa.String(length=300), nullable=True),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _fk_org(),
        sa.ForeignKeyConstraint(
            ["integration_id"], ["monitoring_integrations.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["event_id"], ["events.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("integration_id", "event_id", name="uq_monitoring_forwards_event"),
    )
    op.create_index(
        "ix_monitoring_forwards_org_created",
        "monitoring_forwards",
        ["org_id", "created_at", "id"],
    )
    op.create_index(
        "ix_monitoring_forwards_due", "monitoring_forwards", ["status", "next_attempt_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_monitoring_forwards_due", table_name="monitoring_forwards")
    op.drop_index("ix_monitoring_forwards_org_created", table_name="monitoring_forwards")
    op.drop_table("monitoring_forwards")
    op.drop_index("ix_monitoring_integrations_org", table_name="monitoring_integrations")
    op.drop_table("monitoring_integrations")
    op.drop_index("ix_incident_events_org_event", table_name="incident_events")
    op.drop_table("incident_events")
    op.drop_index("ix_incidents_org_opened", table_name="incidents")
    op.drop_table("incidents")
