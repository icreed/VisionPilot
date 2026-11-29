"""Checks that only mean something on real Postgres (JSONB, constraints, concurrency).

Skipped unless ``DATABASE_URL`` names a Postgres database whose schema was created by
``alembic upgrade head``. Run with ``make test-pg``. The rest of the suite stays on in-memory
SQLite (see conftest); these tests build their own engine and never touch that fixture.

The tests create rows with random slugs and remove them afterwards, so a shared dev database is
safe, but point them at a throwaway one anyway.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from app.models import Base

PG_URL = os.environ.get("DATABASE_URL", "")
IS_PG = PG_URL.startswith(("postgresql://", "postgresql+asyncpg://"))

pytestmark = [
    pytest.mark.pg,
    pytest.mark.skipif(not IS_PG, reason="needs DATABASE_URL pointing at Postgres (make test-pg)"),
]


@pytest.fixture
async def pg() -> AsyncIterator[AsyncEngine]:
    url = PG_URL.replace("postgresql://", "postgresql+asyncpg://", 1)
    eng = create_async_engine(url, poolclass=NullPool)
    yield eng
    await eng.dispose()


@pytest.fixture
async def org_slug(pg: AsyncEngine) -> AsyncIterator[str]:
    slug = f"pgtest-{uuid.uuid4().hex[:12]}"
    yield slug
    async with pg.begin() as conn:
        await conn.execute(sa.text("DELETE FROM organizations WHERE slug = :s"), {"s": slug})


async def _insert_org(conn, slug: str, name: str = "pg test") -> None:  # noqa: ANN001
    await conn.execute(
        sa.text(
            "INSERT INTO organizations (id, name, slug, media_retention_days, event_retention_days,"
            " max_cameras, timezone, plan, created_at, updated_at)"
            " VALUES (:id, :name, :slug, 30, 365, 5, 'UTC', 'free', now(), now())"
        ),
        {"id": f"org_{uuid.uuid4().hex[:20]}", "name": name, "slug": slug},
    )


class TestJsonb:
    async def test_every_json_column_is_jsonb_after_migrations(self, pg: AsyncEngine) -> None:
        json_columns = [
            (table.name, column.name)
            for table in Base.metadata.tables.values()
            for column in table.columns
            if isinstance(column.type, sa.JSON) and "postgresql" in column.type._variant_mapping
        ]
        assert json_columns, "expected JSON columns in the model"
        async with pg.connect() as conn:
            rows = (
                await conn.execute(
                    sa.text(
                        "SELECT table_name, column_name, data_type FROM information_schema.columns"
                        " WHERE table_schema = current_schema()"
                    )
                )
            ).all()
        actual = {(t, c): d for t, c, d in rows}
        wrong = [k for k in json_columns if actual.get(k) != "jsonb"]
        assert wrong == []

    async def test_jsonb_containment_and_path_operators(self, pg: AsyncEngine) -> None:
        async with pg.connect() as conn:
            value = (
                await conn.execute(
                    sa.text("SELECT CAST(:doc AS jsonb) @> CAST(:part AS jsonb)"),
                    {"doc": '{"a": {"b": [1, 2]}, "c": 3}', "part": '{"a": {"b": [2]}}'},
                )
            ).scalar_one()
            text = (
                await conn.execute(
                    sa.text("SELECT CAST(:doc AS jsonb) -> 'a' ->> 'k'"),
                    {"doc": '{"a": {"k": "v"}}'},
                )
            ).scalar_one()
        assert value is True
        assert text == "v"


class TestConstraints:
    async def test_unique_and_not_null_are_enforced(self, pg: AsyncEngine, org_slug: str) -> None:
        async with pg.begin() as conn:
            await _insert_org(conn, org_slug)
        with pytest.raises(IntegrityError):
            async with pg.begin() as conn:
                await _insert_org(conn, org_slug)
        with pytest.raises(IntegrityError):
            async with pg.begin() as conn:
                await conn.execute(
                    sa.text("INSERT INTO organizations (id, name, slug) VALUES (:i, NULL, :s)"),
                    {"i": f"org_{uuid.uuid4().hex[:20]}", "s": f"{org_slug}-n"},
                )

    async def test_check_constraint_violations_surface_as_integrity_errors(
        self, pg: AsyncEngine
    ) -> None:
        """Proves the driver path for a CHECK failure; the table is temporary."""
        async with pg.connect() as conn:
            await conn.execute(sa.text("CREATE TEMP TABLE vp_check (n int CHECK (n > 0))"))
            with pytest.raises(IntegrityError):
                await conn.execute(sa.text("INSERT INTO vp_check VALUES (0)"))
            await conn.rollback()

    async def test_phase5_enum_columns_have_check_constraints(self, pg: AsyncEngine) -> None:
        """The migration f8b0d2e4a678 adds one CHECK per enum-like phase 5 column."""
        from test_phase5_schema import migration

        async with pg.connect() as conn:
            found = {
                row[0]: row[1]
                for row in (
                    await conn.execute(
                        sa.text(
                            "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint"
                            " WHERE contype = 'c' AND conname LIKE 'ck\\_%\\_values'"
                        )
                    )
                ).all()
            }
        for table, column, values in migration.CHECKS:
            definition = found.get(migration.constraint_name(table, column))
            assert definition is not None, f"missing CHECK on {table}.{column}"
            assert all(f"'{v}'" in definition for v in values)

    async def test_check_rejects_a_value_outside_the_set(self, pg: AsyncEngine) -> None:
        with pytest.raises(IntegrityError):
            async with pg.begin() as conn:
                await conn.execute(
                    sa.text(
                        "INSERT INTO model_costs (id, org_id, kind, calls, cost_micros, created_at)"
                        " VALUES (:i, 'org_x', 'bogus', 1, 0, now())"
                    ),
                    {"i": f"mco_{uuid.uuid4().hex[:20]}"},
                )


class TestUsagePartitions:
    async def test_partition_is_created_over_rows_already_in_default(self, pg: AsyncEngine) -> None:
        from app.services.metering import safe_partition_statements

        period = "209901"
        org = f"org_{uuid.uuid4().hex[:20]}"
        try:
            async with pg.begin() as conn:
                await conn.execute(
                    sa.text(
                        "INSERT INTO usage_meter (period, org_id, metric, dimension, value, updated_at)"
                        " VALUES (:p, :o, 'frames', '', 7, now())"
                    ),
                    {"p": period, "o": org},
                )
                where = (
                    await conn.execute(
                        sa.text(
                            "SELECT tableoid::regclass::text FROM usage_meter WHERE org_id = :o"
                        ),
                        {"o": org},
                    )
                ).scalar_one()
            assert where == "usage_meter_default"
            async with pg.begin() as conn:
                for statement in safe_partition_statements(2099, 1, 1):
                    await conn.execute(sa.text(statement))
            async with pg.connect() as conn:
                row = (
                    await conn.execute(
                        sa.text(
                            "SELECT tableoid::regclass::text, value FROM usage_meter"
                            " WHERE org_id = :o"
                        ),
                        {"o": org},
                    )
                ).one()
            assert tuple(row) == ("usage_meter_209901", 7)
            # Running it again is harmless.
            async with pg.begin() as conn:
                for statement in safe_partition_statements(2099, 1, 1):
                    await conn.execute(sa.text(statement))
        finally:
            async with pg.begin() as conn:
                await conn.execute(sa.text("DELETE FROM usage_meter WHERE org_id = :o"), {"o": org})
                await conn.execute(sa.text("DROP TABLE IF EXISTS usage_meter_209901"))


class TestConcurrency:
    async def test_row_lock_serialises_concurrent_increments(
        self, pg: AsyncEngine, org_slug: str
    ) -> None:
        async with pg.begin() as conn:
            await _insert_org(conn, org_slug)

        async def bump() -> None:
            async with pg.begin() as conn:
                current = (
                    await conn.execute(
                        sa.text("SELECT max_cameras FROM organizations WHERE slug = :s FOR UPDATE"),
                        {"s": org_slug},
                    )
                ).scalar_one()
                await asyncio.sleep(0.01)
                await conn.execute(
                    sa.text("UPDATE organizations SET max_cameras = :v WHERE slug = :s"),
                    {"v": current + 1, "s": org_slug},
                )

        await asyncio.gather(*(bump() for _ in range(15)))
        async with pg.connect() as conn:
            final = (
                await conn.execute(
                    sa.text("SELECT max_cameras FROM organizations WHERE slug = :s"),
                    {"s": org_slug},
                )
            ).scalar_one()
        assert final == 5 + 15

    async def test_concurrent_inserts_of_one_key_leave_exactly_one_row(
        self, pg: AsyncEngine, org_slug: str
    ) -> None:
        async def attempt() -> bool:
            try:
                async with pg.begin() as conn:
                    await _insert_org(conn, org_slug)
                return True
            except (IntegrityError, DBAPIError):
                return False

        results = await asyncio.gather(*(attempt() for _ in range(8)))
        assert results.count(True) == 1

    async def test_skip_locked_lets_two_workers_claim_different_rows(
        self, pg: AsyncEngine, org_slug: str
    ) -> None:
        """The claim pattern the sweeps rely on: a locked row is skipped, not waited on."""
        slug_a, slug_b = f"{org_slug}-a", f"{org_slug}-b"
        async with pg.begin() as conn:
            await _insert_org(conn, slug_a)
            await _insert_org(conn, slug_b)
        query = sa.text(
            "SELECT slug FROM organizations WHERE slug IN (:a, :b) ORDER BY slug"
            " LIMIT 1 FOR UPDATE SKIP LOCKED"
        )
        try:
            async with pg.connect() as first, pg.connect() as second:
                claimed_first = (
                    await first.execute(query, {"a": slug_a, "b": slug_b})
                ).scalar_one()
                claimed_second = (
                    await second.execute(query, {"a": slug_a, "b": slug_b})
                ).scalar_one()
                await first.rollback()
                await second.rollback()
            assert {claimed_first, claimed_second} == {slug_a, slug_b}
        finally:
            async with pg.begin() as conn:
                await conn.execute(
                    sa.text("DELETE FROM organizations WHERE slug IN (:a, :b)"),
                    {"a": slug_a, "b": slug_b},
                )
