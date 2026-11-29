"""CHECK constraints for the phase 5 enum-like string columns (Postgres only)

Revision ID: f8b0d2e4a678
Revises: e7a9c1d3f567
Create Date: 2026-10-07 09:00:00.000000

SQLAlchemy 2 does not create CHECK constraints for ``Enum(native_enum=False)`` unless asked, so
these columns accepted any string. The value sets below are literal copies of the values the code
writes (see the comments on the model columns). SQLite cannot add constraints without a table
rebuild and runs the same code paths in tests, so this migration does nothing there.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "f8b0d2e4a678"
down_revision: str | None = "e7a9c1d3f567"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: (table, column, allowed values)
CHECKS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("one_time_tokens", "purpose", ("INVITE", "PASSWORD_RESET", "EMAIL_VERIFY")),
    ("org_plan_state", "status", ("active", "trialing", "past_due", "canceled")),
    ("billing_events", "outcome", ("applied", "ignored", "ignored_stale")),
    ("model_costs", "kind", ("detect", "pose", "vlm")),
    ("webhook_deliveries", "status", ("pending", "delivered", "failed")),
    ("data_exports", "status", ("pending", "running", "ready", "failed", "expired")),
    ("deletion_requests", "status", ("scheduled", "cancelled", "running", "completed")),
)


def constraint_name(table: str, column: str) -> str:
    return f"ck_{table}_{column}_values"


def add_statements() -> list[str]:
    """``ALTER TABLE ... ADD CONSTRAINT ... NOT VALID`` text for every check, in order.

    ``NOT VALID`` takes only a brief lock and checks new writes at once. The scan of existing rows
    happens in ``VALIDATE CONSTRAINT``, which holds a weaker lock and runs outside the DDL
    transaction (see ``upgrade``), so a large table is not blocked while it is read.
    """
    out = []
    for table, column, values in CHECKS:
        allowed = ", ".join(f"'{v}'" for v in values)
        out.append(
            f"ALTER TABLE {table} ADD CONSTRAINT {constraint_name(table, column)} "
            f"CHECK ({column} IN ({allowed})) NOT VALID"
        )
    return out


def validate_statements() -> list[str]:
    """``VALIDATE CONSTRAINT`` text for every check, in order."""
    return [
        f"ALTER TABLE {table} VALIDATE CONSTRAINT {constraint_name(table, column)}"
        for table, column, _ in CHECKS
    ]


def drop_statements() -> list[str]:
    return [
        f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {constraint_name(table, column)}"
        for table, column, _ in CHECKS
    ]


def upgrade_statements() -> list[str]:
    """Each ``DROP CONSTRAINT IF EXISTS`` directly followed by its ``ADD``, in order.

    The ADD statements commit before ``VALIDATE`` runs. If a validate fails, the revision stays
    unstamped and constraints from the failed run remain, so dropping first makes a re-run safe.
    """
    return [s for pair in zip(drop_statements(), add_statements(), strict=True) for s in pair]


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    for statement in upgrade_statements():
        op.execute(statement)
    # Outside the migration transaction, so the ADD locks are released before the table scan.
    with op.get_context().autocommit_block():
        for statement in validate_statements():
            op.execute(statement)


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    for statement in drop_statements():
        op.execute(statement)
