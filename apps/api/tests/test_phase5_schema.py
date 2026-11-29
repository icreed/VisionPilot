"""Schema checks that run on SQLite: one migration head and enum CHECK sets that match the code."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from visionpilot_core.contracts import ModelUsage
from visionpilot_core.enums import TokenPurpose


def load_migration():  # noqa: ANN201
    """Import the migration by path: ``alembic`` resolves to the library, not this directory."""
    path = (
        Path(__file__).resolve().parents[1] / "alembic/versions/20261007_0900_phase5_enum_checks.py"
    )
    spec = importlib.util.spec_from_file_location("phase5_enum_checks", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


migration = load_migration()


def test_single_alembic_head() -> None:
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "alembic"))
    script = ScriptDirectory.from_config(config)
    heads = script.get_heads()
    assert len(heads) == 1
    # The phase 5 revision is still part of the one chain, whatever was added after it.
    chain = {rev.revision for rev in script.walk_revisions()}
    assert migration.revision in chain


def test_check_sets_match_the_values_the_code_writes() -> None:
    sets = {(t, c): set(v) for t, c, v in migration.CHECKS}
    assert sets[("one_time_tokens", "purpose")] == {p.value for p in TokenPurpose}
    kinds = ModelUsage.model_fields["kind"].annotation.__args__  # type: ignore[union-attr]
    # ``fewshot`` was added later; revision d4f6b8c2e135 widens the constraint (see
    # test_feedback_learning.py).
    assert sets[("model_costs", "kind")] == set(kinds) - {"fewshot"}


def test_statements_are_one_per_column_and_reversible() -> None:
    add, drop = migration.add_statements(), migration.drop_statements()
    assert len(add) == len(drop) == len(migration.CHECKS)
    assert add[0] == (
        "ALTER TABLE one_time_tokens ADD CONSTRAINT ck_one_time_tokens_purpose_values "
        "CHECK (purpose IN ('INVITE', 'PASSWORD_RESET', 'EMAIL_VERIFY')) NOT VALID"
    )
    assert all(s.endswith("NOT VALID") for s in add)
    validate = migration.validate_statements()
    assert len(validate) == len(migration.CHECKS)
    assert all("VALIDATE CONSTRAINT ck_" in s for s in validate)
    assert all("DROP CONSTRAINT IF EXISTS ck_" in s for s in drop)
    # Retry-safe: every ADD is directly preceded by the DROP ... IF EXISTS of the same constraint.
    up = migration.upgrade_statements()
    assert len(up) == 2 * len(migration.CHECKS)
    assert up[0::2] == drop
    assert up[1::2] == add
