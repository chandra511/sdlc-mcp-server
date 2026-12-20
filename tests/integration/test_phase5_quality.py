"""Phase 5: quality, testing and security evidence, and the gates that depend on it.

The fast tests drive the gates with recorded evidence. ``test_quality_pipeline_end_to_end`` generates a real
backend and frontend, installs them, runs every quality/testing/security tool and advances through both gates
without overrides (several minutes; needs PyPI and npm). Run it with ``SDLC_SLOW_TESTS=1``.
"""

from __future__ import annotations

import os
from typing import Any

import pytest
from mcp import Client

from sdlc_forge.app import App
from sdlc_forge.db.models import Project, ScanRun, TestRun
from sdlc_forge.services import findings as fnd
from sdlc_forge.services import gate_evidence as ev
from sdlc_forge.services.common import get_project

from .test_phase3_backend import _design, call, fails


def failing(gate: dict[str, Any]) -> set[str]:
    return {r["rule"] for r in gate["results"] if not r["passed"]}


async def _to_implementation(c: Client, slug: str) -> None:
    for phase in ("requirements", "design", "implementation"):
        await call(
            c,
            "lifecycle_advance",
            project=slug,
            to_phase=phase,
            override_reason="Earlier gates are covered by their own tests",
        )


def _evidence(app: App, slug: str, *, ok: bool = True, coverage: float = 92.0) -> None:
    with app.db.session() as s:
        p = get_project(s, slug)
        for kind in ("backend", "frontend", "e2e"):
            s.add(
                TestRun(
                    project_id=p.id,
                    kind=kind,
                    tool="x",
                    ok=ok,
                    total=5,
                    passed=5 if ok else 4,
                    failed=0 if ok else 1,
                    coverage=coverage if kind == "backend" else None,
                    failures=[] if ok else [{"test": "t::a", "message": "boom"}],
                )
            )
        for t in ("backend", "frontend"):
            for cat in ("lint", "typecheck", "dependencies"):
                s.add(ScanRun(project_id=p.id, category=cat, tool="x", target=t, ok=True, summary={}))
        for cat in ("sast", "secrets"):
            s.add(ScanRun(project_id=p.id, category=cat, tool="x", target="repo", ok=True, summary={}))


def write_stubbed_endpoints(app: App, slug: str) -> None:
    """Stand in for the developer: replace each generated 501 stub line with code that returns."""
    for f in (app.workspace.project_dir(slug) / "backend").rglob("*"):
        if f.suffix not in (".py", ".ts") or "node_modules" in f.parts or ".venv" in f.parts:
            continue
        lines = f.read_text(encoding="utf-8").splitlines(keepends=True)
        if not any(ev.STUB_MARKER in line for line in lines):
            continue
        out = []
        for line in lines:
            if ev.STUB_MARKER in line:
                indent = line[: len(line) - len(line.lstrip())]
                line = f"{indent}return None\n" if f.suffix == ".py" else f"{indent}return;\n"
            out.append(line)
        f.write_text("".join(out), encoding="utf-8")


async def test_gates_follow_the_evidence(app: App) -> None:
    async with Client(app.server) as c:
        slug = await _design(c)
        await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        await call(c, "backend_add_auth", project=slug)
        await call(c, "frontend_scaffold", project=slug)
        await _to_implementation(c, slug)

        gate = (await call(c, "lifecycle_gates", project=slug))["next_gate"]
        assert failing(gate) == {
            "lint-clean",
            "typecheck-clean",
            "unit-tests-green",
            "coverage",
            "endpoints-implemented",  # the designed custom endpoint is still the generated stub
        }
        assert gate["results"][1]["evidence"] == {"backend": "never run", "frontend": "never run"}

        write_stubbed_endpoints(app, slug)  # the developer writes the custom endpoint
        _evidence(app, slug, ok=True, coverage=61.0)
        gate = (await call(c, "lifecycle_gates", project=slug))["next_gate"]
        assert failing(gate) == {"coverage"}
        cov = next(r for r in gate["results"] if r["rule"] == "coverage")["evidence"]
        assert cov == {"coverage": 61.0, "minimum": 80}

        _evidence(app, slug, ok=True)
        bug = await call(
            c,
            "defect_create",
            project=slug,
            title="Checkout loses orders",
            severity="S1",
            steps="Pay twice",
            expected="One order",
            actual="None",
        )
        assert bug["key"] == "BUG-001" and bug["found_in_version"] == "0.1.0"
        res = await call(c, "lifecycle_advance", project=slug, to_phase="testing")
        assert not res["advanced"] and failing(res) == {"no-blocking-defects"}
        await call(c, "defect_update", project=slug, key="BUG-001", status="verified")
        assert (await call(c, "defect_list", project=slug, open_only=True)) == []
        res = await call(c, "lifecycle_advance", project=slug, to_phase="testing")
        assert res["advanced"] and not res.get("overridden")

        # testing -> staging: all scans exist; an open high vulnerability blocks until triaged.
        with app.db.session() as s:
            p = get_project(s, slug)
            fnd.record_scan(
                s,
                p,
                category="dependencies",
                tool="pip-audit",
                target="backend",
                ok=False,
                summary={},
                findings=[
                    {
                        "rule": "pip-audit:PYSEC-1",
                        "severity": "high",
                        "title": "RCE",
                        "package": "foo",
                        "version": "1.0",
                        "advisory": "CVE-2026-1",
                    }
                ],
            )
        gate = (await call(c, "lifecycle_gates", project=slug))["next_gate"]
        assert failing(gate) == {"dependency-audit"}
        found = await call(c, "findings_list", project=slug, scan="dependencies")
        fid = found["findings"][0]["id"]
        assert "reason" in await fails(c, "finding_triage", project=slug, finding_id=fid, status="accepted")
        await call(
            c,
            "finding_triage",
            project=slug,
            finding_id=fid,
            status="accepted",
            reason="Not reachable: foo is only used by the build script",
        )
        gate = (await call(c, "lifecycle_gates", project=slug))["next_gate"]
        assert gate["passed"], failing(gate)

        # A failing test run takes the gate back down.
        _evidence(app, slug, ok=False)
        gate = (await call(c, "lifecycle_gates", project=slug))["next_gate"]
        assert {"api-tests-green", "e2e-green"} <= failing(gate)
        runs = await call(c, "test_report", project=slug)
        backend_latest = runs["kinds"]["backend"]["latest"]
        assert backend_latest["failures"] == [{"test": "t::a", "message": "boom"}]
        assert "t::a" in runs["kinds"]["backend"]["flaky_candidates"]
        d = await call(
            c, "defect_from_test_failure", project=slug, test_run_id=backend_latest["id"], test="t::a"
        )
        assert d["test_name"] == "t::a" and d["severity"] == "S3"


async def test_destructive_migration_must_be_confirmed_for_gate(app: App) -> None:
    async with Client(app.server) as c:
        slug = await _design(c)
        await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        versions = app.workspace.project_dir(slug) / "backend/migrations/versions"
        (versions / "0001_drop.py").write_text(
            'revision = "abc123"\ndown_revision = None\nfrom alembic import op\n\n'
            'def upgrade():\n    op.drop_column("orders", "note")\n\n'
            "def downgrade():\n    pass\n",
            encoding="utf-8",
        )
        from sdlc_forge.services import gate_evidence as ev

        with app.db.session() as s:
            p = get_project(s, slug)
            ok, evidence = ev.migrations_reviewed(s, p)
            assert not ok and "drops column" in evidence["unconfirmed_destructive"][0]
            from sdlc_forge.services import backend as be

            be.set_backend_state(p, acknowledged_migrations=["abc123"])
        with app.db.session() as s:
            ok, _ = ev.migrations_reviewed(s, get_project(s, slug))
            assert ok


async def test_docs_stubs_and_tool_guards(app: App) -> None:
    async with Client(app.server) as c:
        slug = await _design(c)
        req = await call(
            c,
            "requirement_add",
            project=slug,
            title="Customers order bread",
            priority="must",
            acceptance_criteria=["An order is saved"],
        )
        story = await call(
            c,
            "story_create",
            project=slug,
            title="Order bread",
            as_a="customer",
            i_want="to order",
            so_that="I get bread",
            requirement_keys=[req["key"]],
            acceptance_criteria=[
                "Given a product When I order Then an order exists",
                "Given no product When I order Then I see an error",
            ],
        )
        plan = await call(c, "test_plan_generate", project=slug)
        text = (app.workspace.project_dir(slug) / "docs/test-plan.md").read_text(encoding="utf-8")
        assert plan["stories"] == 1 and "at least **80%** coverage" in text and req["key"] in text
        await call(
            c,
            "story_update",
            project=slug,
            key=story["key"],
            status="done",
            force=True,
            force_reason="Test fixture: marking done directly",
        )
        uat = await call(c, "uat_checklist", project=slug, version="1.0.0")
        assert uat["stories"] == 1 and "Sign-off" in (
            app.workspace.project_dir(slug) / "docs/uat-1.0.0.md"
        ).read_text(encoding="utf-8")

        assert "backend_scaffold" in await fails(c, "test_cases_from_story", project=slug, story=story["key"])
        await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        stub = await call(c, "test_cases_from_story", project=slug, story=story["key"])
        code = (app.workspace.project_dir(slug) / stub["file"].split("/", 1)[1]).read_text(encoding="utf-8")
        assert stub["tests"] == 2 and code.count("@pytest.mark.skip") == 2 and "Then an order exists" in code
        assert "already exists" in await fails(c, "test_cases_from_story", project=slug, story=story["key"])

        for tool in ("quality_lint", "quality_typecheck", "sast_scan", "sbom_generate"):
            assert "install" in await fails(c, tool, project=slug), tool
        assert "max_minutes" in await fails(c, "dast_scan", project=slug, max_minutes=99)
        assert "S1" in await fails(c, "defect_create", project=slug, title="x", severity="S9")
        tools = {t.name for t in (await c.list_tools()).tools}
        assert {
            "quality_lint",
            "test_run",
            "smoke_test",
            "perf_test",
            "dependency_audit",
            "secret_scan",
            "sbom_generate",
            "findings_list",
            "finding_triage",
            "code_review",
        } <= tools


@pytest.mark.skipif(
    not os.environ.get("SDLC_SLOW_TESTS"), reason="set SDLC_SLOW_TESTS=1 (installs from npm/PyPI)"
)
async def test_quality_pipeline_end_to_end(app: App) -> None:
    async with Client(app.server, read_timeout_seconds=3600) as c:
        slug = await _design(c)
        await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        await call(c, "backend_add_auth", project=slug)
        assert (await call(c, "backend_install", project=slug))["ok"]
        assert (await call(c, "db_migration_create", project=slug, message="initial schema"))["ok"]
        smoke = await call(c, "smoke_test", project=slug)  # tables don't exist yet
        assert not smoke["ok"] and "db_migrate" in smoke["hint"]
        assert (await call(c, "db_migrate", project=slug))["ok"]
        await call(c, "frontend_scaffold", project=slug)
        assert (await call(c, "frontend_install", project=slug))["ok"]

        lint = await call(c, "quality_lint", project=slug)
        assert lint["backend"]["errors"] == 0 and lint["frontend"]["errors"] == 0, lint
        types = await call(c, "quality_typecheck", project=slug)
        assert types["backend"]["ok"] and types["frontend"]["ok"], types
        tests = await call(c, "test_run", project=slug)
        assert tests["ok"] and tests["backend"]["coverage_percent"] >= 80
        assert (await call(c, "smoke_test", project=slug))["ok"]
        perf = await call(c, "perf_test", project=slug, path="/healthz", users=5, duration_seconds=3)
        assert perf["metrics"]["requests"] > 0 and perf["metrics"]["errors"] == 0
        sast = await call(c, "sast_scan", project=slug)
        assert sast["ok"] and sast["frontend"]["issues"] == 0 and not sast["frontend"].get("skipped"), sast[
            "frontend"
        ]["top"]
        # an XSS sink in the frontend is a high finding (and would block the testing -> staging gate)
        sink = app.workspace.project_dir(slug) / "frontend/src/Sink.tsx"
        sink.write_text(
            "export function Sink({ html }: { html: string }) {\n"
            "  return <div dangerouslySetInnerHTML={{ __html: html }} />;\n}\n",
            encoding="utf-8",
        )
        sast = await call(c, "sast_scan", project=slug)
        assert not sast["ok"] and sast["frontend"]["high_or_worse"] >= 1, sast
        sink.unlink()
        assert (await call(c, "sast_scan", project=slug))["ok"]
        deps = await call(c, "dependency_audit", project=slug)
        assert deps["backend"]["ok"] and deps["frontend"]["ok"], deps
        assert (await call(c, "secret_scan", project=slug))["ok"]
        sbom = await call(c, "sbom_generate", project=slug)
        assert sbom["backend"]["components"] > 30 and sbom["frontend"]["components"] > 100

        write_stubbed_endpoints(app, slug)
        await _to_implementation(c, slug)
        for phase in ("testing", "staging"):
            res = await call(c, "lifecycle_advance", project=slug, to_phase=phase)
            assert res["advanced"] and not res.get("overridden"), failing(res)
        with app.db.session() as s:
            assert get_project(s, slug).phase == "staging"
            assert isinstance(s.get(Project, get_project(s, slug).id), Project)
