"""Static checks on the operations files that cannot be run here (no Docker, cluster or CI).

They catch syntax errors, missing probes, secrets left in templates, and drift between the load
test criteria and the plan in docs/SCALABILITY.md.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tools" / "loadtest"))

import lib  # noqa: E402  (path set above)


def _docs(path: Path) -> list[dict]:
    return [d for d in yaml.safe_load_all(path.read_text()) if d]


class TestManifests:
    def test_every_manifest_parses(self) -> None:
        files = list((ROOT / "deploy" / "k8s").glob("*.yaml"))
        files += [ROOT / "docker-compose.prod.yml", ROOT / ".github" / "workflows" / "ci.yml"]
        assert len(files) >= 8
        for path in files:
            assert _docs(path), path

    def test_api_has_liveness_readiness_and_startup_probes(self) -> None:
        deploy = next(d for d in _docs(ROOT / "deploy/k8s/api.yaml") if d["kind"] == "Deployment")
        container = deploy["spec"]["template"]["spec"]["containers"][0]
        assert container["livenessProbe"]["httpGet"]["path"] == "/api/health"
        assert container["readinessProbe"]["httpGet"]["path"] == "/api/health/ready"
        assert "startupProbe" in container

    def test_migration_is_a_job_that_runs_alembic(self) -> None:
        job = _docs(ROOT / "deploy/k8s/migrate-job.yaml")[0]
        assert job["kind"] == "Job"
        assert job["spec"]["template"]["spec"]["containers"][0]["command"][:3] == [
            "alembic",
            "upgrade",
            "head",
        ]

    def test_compose_runs_migrate_before_the_services(self) -> None:
        services = _docs(ROOT / "docker-compose.prod.yml")[0]["services"]
        assert services["migrate"]["command"] == ["alembic", "upgrade", "head"]
        for name in ("api", "ingest", "inference"):
            dep = services[name]["depends_on"]["migrate"]["condition"]
            assert dep == "service_completed_successfully"

    def test_templates_contain_no_secret_values(self) -> None:
        secret_names = re.compile(
            r"(SECRET|PASSWORD|TOKEN|API_KEY|ENCRYPTION_KEY)[A-Z_]*\s*[:=]\s*(?P<v>\S+)"
        )
        paths = [
            ROOT / "deploy" / "env.production.example",
            ROOT / "docker-compose.prod.yml",
            *(ROOT / "deploy" / "k8s").glob("*.yaml"),
        ]
        for path in paths:
            for line in path.read_text().splitlines():
                if line.lstrip().startswith("#"):
                    continue
                m = secret_names.search(line)
                if not m:
                    continue
                value = m.group("v").strip("\"'")
                # Empty, a ${VAR} reference, or a placeholder are fine; a literal value is not.
                assert (
                    not value
                    or value.startswith("${")
                    or value in {"[]", "{}"}
                    or "example" in value.lower()
                    or value.endswith(("_KEY", "_PASSWORD", "_SECRET", "_TOKEN"))
                    or value.startswith(("USER:", "-", "|"))
                ), f"{path.name}: {line.strip()}"
        assert not list((ROOT / "deploy" / "k8s").glob("*secret*.yaml"))

    def test_ci_runs_alembic_then_pg_tests_on_a_postgres_service(self) -> None:
        ci = _docs(ROOT / ".github/workflows/ci.yml")[0]
        job = ci["jobs"]["postgres"]
        assert "postgres" in job["services"]
        steps = " ".join(str(s.get("run", "")) for s in job["steps"])
        assert steps.index("db-upgrade") < steps.index("-m pg")
        assert "alembic heads" in steps


class TestLoadTestCriteria:
    def test_every_scenario_has_criteria_and_a_plan_row(self) -> None:
        criteria = json.loads((ROOT / "tools/loadtest/criteria.json").read_text())
        scenarios = {k for k in criteria if not k.startswith("_")}
        assert scenarios == {
            "sessions",
            "ingest",
            "mqtt",
            "command",
            "burst",
            "webhooks",
            "soak",
            "failover",
        }
        plan = (ROOT / "docs/SCALABILITY.md").read_text()
        assert "tools/loadtest/criteria.json" in plan

    def test_numbers_in_the_plan_match_the_criteria_file(self) -> None:
        criteria = json.loads((ROOT / "tools/loadtest/criteria.json").read_text())
        plan = (ROOT / "docs/SCALABILITY.md").read_text()
        for scenario, key in [
            ("sessions", "list_events_p95_ms"),
            ("command", "round_trip_p95_ms"),
            ("mqtt", "broker_latency_p99_ms"),
        ]:
            bound = criteria[scenario][key]["max"]
            assert f"`{key}` <= {int(bound)}" in plan, (scenario, key)

    def test_runner_parses_and_every_scenario_is_wired(self) -> None:
        import run

        parser = run.build_parser()
        for name in run.SCENARIOS:
            assert parser.parse_args([name]).scenario == name
            lib.load_criteria(name)

    def test_percentile_and_evaluate(self) -> None:
        assert lib.percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 95) == 10
        assert lib.percentile([5.0], 50) == 5.0
        assert lib.percentile([], 95) != lib.percentile([], 95)  # NaN
        rules = {"p95": {"max": 300}, "rate": {"min": 10}}
        assert lib.evaluate({"p95": 250, "rate": 11}, rules) == []
        assert len(lib.evaluate({"p95": 301, "rate": 9}, rules)) == 2
        assert lib.evaluate({"p95": float("nan"), "rate": 11}, rules) == ["p95: not measured"]
        assert lib.evaluate({"rate": 11}, rules) == ["p95: not measured"]


class TestMigrations:
    def test_alembic_has_a_single_head(self) -> None:
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        cfg = Config(str(ROOT / "apps/api/alembic.ini"))
        cfg.set_main_option("script_location", str(ROOT / "apps/api/alembic"))
        assert len(ScriptDirectory.from_config(cfg).get_heads()) == 1
