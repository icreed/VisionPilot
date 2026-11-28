"""plans, metering, quotas, billing events and model cost

Revision ID: d6f8a0b2c456
Revises: c5e7a9b1d345
Create Date: 2026-10-05 09:00:00.000000

``usage_meter`` is range-partitioned by month on Postgres and a plain table elsewhere. The
Postgres branch is not exercised by the test suite (SQLite only); see docs/VERIFICATION.md.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa

from alembic import op

revision: str = "d6f8a0b2c456"
down_revision: str | None = "c5e7a9b1d345"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MONTHS_BEHIND = 2
MONTHS_AHEAD = 14


def _json() -> sa.types.TypeEngine:
    from sqlalchemy.dialects.postgresql import JSONB

    return sa.JSON().with_variant(JSONB, "postgresql")


def _stamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    ]


def _month_ranges() -> list[tuple[str, str]]:
    now = datetime.now(UTC)
    index = now.year * 12 + (now.month - 1) - MONTHS_BEHIND
    out = []
    for offset in range(MONTHS_BEHIND + MONTHS_AHEAD + 1):
        year, month = divmod(index + offset, 12)
        ny, nm = divmod(index + offset + 1, 12)
        out.append((f"{year}{month + 1:02d}", f"{ny}{nm + 1:02d}"))
    return out


def _create_usage_meter() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            """
            CREATE TABLE usage_meter (
                period varchar(6) NOT NULL,
                org_id varchar(32) NOT NULL,
                metric varchar(24) NOT NULL,
                dimension varchar(24) NOT NULL DEFAULT '',
                value bigint NOT NULL DEFAULT 0,
                updated_at timestamptz NOT NULL,
                PRIMARY KEY (period, org_id, metric, dimension)
            ) PARTITION BY RANGE (period)
            """
        )
        # Rows outside the pre-created months land here instead of failing the insert.
        op.execute("CREATE TABLE usage_meter_default PARTITION OF usage_meter DEFAULT")
        for start, end in _month_ranges():
            op.execute(
                f"CREATE TABLE usage_meter_{start} PARTITION OF usage_meter "
                f"FOR VALUES FROM ('{start}') TO ('{end}')"
            )
        return
    op.create_table(
        "usage_meter",
        sa.Column("period", sa.String(length=6), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("metric", sa.String(length=24), nullable=False),
        sa.Column("dimension", sa.String(length=24), nullable=False, server_default=""),
        sa.Column("value", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("period", "org_id", "metric", "dimension"),
    )


def upgrade() -> None:
    op.create_table(
        "plans",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("key", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("price_cents", sa.Integer(), nullable=False),
        sa.Column("soft_threshold_pct", sa.Integer(), nullable=False),
        sa.Column("limits", _json(), nullable=False),
        sa.Column("processor_price_id", sa.String(length=120), nullable=True),
        sa.Column("active", sa.Boolean(), nullable=False),
        *_stamps(),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("key"),
    )

    op.create_table(
        "org_plan_state",
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("plan_key", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("provider", sa.String(length=24), nullable=True),
        sa.Column("customer_id", sa.String(length=120), nullable=True),
        sa.Column("subscription_id", sa.String(length=120), nullable=True),
        sa.Column("current_period_end", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_event_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("org_id"),
    )
    op.create_index("ix_org_plan_state_customer", "org_plan_state", ["customer_id"])

    _create_usage_meter()

    op.create_table(
        "quota_overrides",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("metric", sa.String(length=24), nullable=False),
        sa.Column("limit_value", sa.BigInteger(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.String(length=300), nullable=False),
        sa.Column("created_by_id", sa.String(length=32), nullable=True),
        *_stamps(),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("org_id", "metric", name="uq_quota_override_org_metric"),
    )

    op.create_table(
        "billing_events",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("provider", sa.String(length=24), nullable=False),
        sa.Column("event_id", sa.String(length=120), nullable=False),
        sa.Column("type", sa.String(length=60), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=True),
        sa.Column("outcome", sa.String(length=40), nullable=False),
        sa.Column("payload_sha256", sa.String(length=64), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider", "event_id", name="uq_billing_event_provider_event"),
    )
    op.create_index("ix_billing_events_received_id", "billing_events", ["received_at", "id"])

    op.create_table(
        "model_costs",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("org_id", sa.String(length=32), nullable=False),
        sa.Column("source_id", sa.String(length=32), nullable=True),
        sa.Column("trigger_id", sa.String(length=32), nullable=True),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("binding_id", sa.String(length=32), nullable=True),
        sa.Column("calls", sa.Integer(), nullable=False),
        sa.Column("cost_micros", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_model_costs_org_created", "model_costs", ["org_id", "created_at"])
    op.create_index("ix_model_costs_created", "model_costs", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_model_costs_created", table_name="model_costs")
    op.drop_index("ix_model_costs_org_created", table_name="model_costs")
    op.drop_table("model_costs")
    op.drop_index("ix_billing_events_received_id", table_name="billing_events")
    op.drop_table("billing_events")
    op.drop_table("quota_overrides")
    # Dropping the parent drops its partitions on Postgres.
    op.drop_table("usage_meter")
    op.drop_index("ix_org_plan_state_customer", table_name="org_plan_state")
    op.drop_table("org_plan_state")
    op.drop_table("plans")
