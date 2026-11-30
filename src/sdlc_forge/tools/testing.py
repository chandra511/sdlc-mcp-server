"""Testing toolset: recorded test runs and reports, smoke and load tests, defects, test plan, UAT."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from sdlc_forge.services import testing as svc
from sdlc_forge.services.common import get_project

if TYPE_CHECKING:
    from sdlc_forge.app import App

Severity = Literal["S1", "S2", "S3", "S4"]
Priority = Literal["P1", "P2", "P3", "P4"]
DefectStatus = Literal["open", "in_progress", "fixed", "verified", "closed", "wont_fix"]


def register(app: App) -> None:
    ts = app.toolsets

    @ts.tool("testing", title="Run tests and record results")
    async def test_run(
        project: str, kind: Literal["all", "backend", "frontend", "e2e"] = "all", coverage: bool = True
    ) -> dict[str, Any]:
        """Run the backend (pytest, with coverage), frontend (Vitest) and/or end-to-end (Playwright) tests and
        record the results as evidence for the phase gates and the test report."""
        with app.db.session() as s:
            return await svc.run_tests(
                s, app.workspace, app.runner, get_project(s, project), kind=kind, coverage=coverage
            )

    @ts.tool("testing", title="Test report", read_only=True, idempotent=True)
    def test_report(project: str, kind: str | None = None, last: int = 20) -> dict[str, Any]:
        """Latest result, trend (pass/fail and coverage over recent runs), pass rate and flaky-test candidates
        (tests that failed in some recent runs and passed in others), per kind."""
        with app.db.session() as s:
            return svc.report(s, get_project(s, project, allow_archived=True), kind=kind, last=last)

    @ts.tool("testing", title="Smoke test a running app")
    def smoke_test(project: str, base_url: str | None = None) -> dict[str, Any]:
        """Check that a running backend is healthy: /healthz, /readyz (database), every public list endpoint
        answers 200 and every protected one refuses anonymous callers. Without base_url, uses (or briefly
        starts) the dev server."""
        with app.db.session() as s:
            return svc.smoke(s, app.workspace, app.procs, get_project(s, project), base_url=base_url)

    @ts.tool("testing", title="Load test an endpoint")
    async def perf_test(
        project: str,
        path: str = "/healthz",
        users: int = 20,
        duration_seconds: float = 15,
        target_p95_ms: float = 300,
        max_error_rate_percent: float = 1.0,
        base_url: str | None = None,
    ) -> dict[str, Any]:
        """Send concurrent GET requests for a while and report requests/second, p50/p95/p99 latency and error
        rate against a p95 target (use the performance NFR). Without base_url, uses (or briefly starts) the
        dev server. Only point it at systems you are allowed to load."""
        with app.db.session() as s:
            return await svc.perf(
                s,
                app.workspace,
                app.runner,
                app.procs,
                get_project(s, project),
                path=path,
                users=users,
                duration_seconds=duration_seconds,
                target_p95_ms=target_p95_ms,
                max_error_rate_percent=max_error_rate_percent,
                base_url=base_url,
            )

    @ts.tool("testing", title="Log a defect")
    def defect_create(
        project: str,
        title: str,
        severity: Severity,
        priority: Priority = "P3",
        steps: str = "",
        expected: str = "",
        actual: str = "",
        environment: str | None = None,
        story_key: str | None = None,
    ) -> dict[str, Any]:
        """Log a defect (BUG-001...). Severity follows sdlc://standards/severity-matrix; open S1/S2 defects
        block the implementation -> testing gate."""
        with app.db.session() as s:
            return svc.defect_create(
                s,
                get_project(s, project),
                title=title,
                severity=severity,
                priority=priority,
                steps=steps,
                expected=expected,
                actual=actual,
                environment=environment,
                story_key=story_key,
                test_name=None,
            )

    @ts.tool("testing", title="Update a defect", idempotent=True)
    def defect_update(
        project: str,
        key: str,
        status: DefectStatus | None = None,
        severity: Severity | None = None,
        priority: Priority | None = None,
        assignee: str | None = None,
        fixed_in_version: str | None = None,
        title: str | None = None,
        actual: str | None = None,
    ) -> dict[str, Any]:
        """Change a defect's status (open, in_progress, fixed, verified, closed, wont_fix) or details."""
        changes = {
            k: v
            for k, v in {
                "status": status,
                "severity": severity,
                "priority": priority,
                "assignee": assignee,
                "fixed_in_version": fixed_in_version,
                "title": title,
                "actual": actual,
            }.items()
            if v is not None
        }
        with app.db.session() as s:
            return svc.defect_update(s, get_project(s, project), key, changes)

    @ts.tool("testing", title="List defects", read_only=True, idempotent=True)
    def defect_list(
        project: str, status: DefectStatus | None = None, open_only: bool = False
    ) -> list[dict[str, Any]]:
        """Defects sorted by severity and priority."""
        with app.db.session() as s:
            return svc.defect_list(
                s, get_project(s, project, allow_archived=True), status=status, open_only=open_only
            )

    @ts.tool("testing", title="Log a defect from a failed test")
    def defect_from_test_failure(
        project: str, test_run_id: str, test: str, severity: Severity = "S3"
    ) -> dict[str, Any]:
        """Create a defect from a failure recorded in a test run (from test_run or test_report)."""
        with app.db.session() as s:
            return svc.defect_from_failure(
                s, get_project(s, project), test_run_id=test_run_id, test=test, severity=severity
            )

    @ts.tool("testing", title="Write the test plan")
    def test_plan_generate(project: str) -> dict[str, Any]:
        """Write docs/test-plan.md: scope, test levels and tools, entry/exit criteria (the gates), requirement
        coverage and each story's acceptance criteria."""
        with app.db.session() as s:
            return svc.test_plan(
                s, app.workspace, get_project(s, project), coverage_min=app.settings.policy.coverage_min
            )

    @ts.tool("testing", title="Acceptance test stubs from a story")
    def test_cases_from_story(project: str, story: str) -> dict[str, Any]:
        """Create backend/tests/acceptance/test_<story>.py with one skipped test per Gherkin criterion, ready
        to implement."""
        with app.db.session() as s:
            return svc.acceptance_stubs(s, app.workspace, get_project(s, project), story)

    @ts.tool("testing", title="Write the UAT checklist")
    def uat_checklist(project: str, version: str | None = None) -> dict[str, Any]:
        """Write docs/uat-<version>.md: a pass/fail table per completed story for the client, with a sign-off
        section."""
        with app.db.session() as s:
            return svc.uat_checklist(s, app.workspace, get_project(s, project), version=version)
