"""Testing & QA: recorded test runs, reports and flaky-test detection, smoke and load tests, defects,
test plan,
acceptance-test stubs from stories, UAT checklist."""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.processes import ProcessManager
from sdlc_forge.core.runner import Runner
from sdlc_forge.core.templates import render
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import ApiEndpoint, Defect, Project, Requirement, TestRun, UserStory
from sdlc_forge.services import backend as be
from sdlc_forge.services import frontend as fe
from sdlc_forge.services.common import get_by_key, next_key, to_dict

SEVERITIES = ("S1", "S2", "S3", "S4")
DEFECT_STATUSES = ("open", "in_progress", "fixed", "verified", "closed", "wont_fix")
OPEN_DEFECT = ("open", "in_progress", "fixed")


def _record(s: Session, project: Project, *, kind: str, tool: str, result: dict[str, Any]) -> dict[str, Any]:
    r = result.get("results") or {}
    run = TestRun(
        project_id=project.id,
        kind=kind,
        tool=tool,
        ok=bool(result.get("ok")),
        total=int(r.get("total", 0)),
        passed=int(r.get("passed", 0)),
        failed=int(r.get("failed", 0)),
        errors=int(r.get("errors", 0)),
        skipped=int(r.get("skipped", 0)),
        coverage=result.get("coverage_percent"),
        duration_seconds=float(result.get("duration_seconds", 0) or 0),
        failures=list(r.get("failures", []))[:50],
        details={k: v for k, v in result.items() if k in ("metrics", "checks", "target")},
    )
    s.add(run)
    s.flush()
    return {"test_run_id": run.id, **result}


async def run_tests(
    s: Session, workspace: Workspace, runner: Runner, project: Project, *, kind: str, coverage: bool
) -> dict[str, Any]:
    kinds = (
        [kind]
        if kind != "all"
        else [
            k
            for k, ok in (
                ("backend", be.backend_state(project).get("scaffolded")),
                ("frontend", fe.state(project).get("scaffolded")),
                ("e2e", fe.state(project).get("scaffolded")),
            )
            if ok
        ]
    )
    if not kinds:
        raise SDLCError("nothing to test yet: scaffold the backend first")
    out: dict[str, Any] = {}
    for k in kinds:
        if k == "backend":
            res = await be.test(workspace, runner, project, path=None, keyword=None, coverage=coverage)
            out[k] = _record(s, project, kind="backend", tool="pytest", result=res)
        elif k == "frontend":
            res = await fe.test(workspace, runner, project)
            out[k] = _record(s, project, kind="frontend", tool="vitest", result=res)
        elif k == "e2e":
            res = await fe.e2e(workspace, runner, project, install_browser=True)
            out[k] = _record(s, project, kind="e2e", tool="playwright", result=res)
        else:
            raise SDLCError("kind must be backend, frontend, e2e or all")
    out["ok"] = all(v.get("ok") for v in out.values() if isinstance(v, dict))
    return out


def report(s: Session, project: Project, *, kind: str | None, last: int) -> dict[str, Any]:
    stmt = select(TestRun).where(TestRun.project_id == project.id)
    if kind:
        stmt = stmt.where(TestRun.kind == kind)
    runs = list(
        s.scalars(stmt.order_by(TestRun.created_at.desc(), TestRun.id.desc()).limit(max(1, min(last, 100))))
    )
    by_kind: dict[str, list[TestRun]] = {}
    for r in runs:
        by_kind.setdefault(r.kind, []).append(r)
    summary = {}
    for k, rs in by_kind.items():
        latest = rs[0]
        failing_sets = [{f["test"] for f in r.failures} for r in rs]
        all_tests = set().union(*failing_sets) if failing_sets else set()
        # A test that both failed and passed across recent runs is a flaky candidate.
        flaky = sorted(
            t
            for t in all_tests
            if 0 < sum(t in fs for fs in failing_sets) < len(failing_sets)
            and any(r.ok or t not in fs for r, fs in zip(rs, failing_sets, strict=True))
        )
        summary[k] = {
            "latest": {**_run_dict(latest)},
            "trend": [
                {
                    "at": r.created_at.isoformat(),
                    "ok": r.ok,
                    "passed": r.passed,
                    "failed": r.failed + r.errors,
                    "coverage": r.coverage,
                }
                for r in reversed(rs)
            ],
            "flaky_candidates": flaky[:20],
            "pass_rate_percent": round(100 * sum(r.ok for r in rs) / len(rs), 1),
        }
    return {"kinds": summary, "runs": len(runs)}


def _run_dict(r: TestRun) -> dict[str, Any]:
    d = to_dict(r)
    d["failures"] = [{"test": f.get("test"), "message": f.get("message")} for f in r.failures[:10]]
    return d


# ---- smoke & load -------------------------------------------------------------------------------


def _get(url: str, token: str | None = None, timeout: float = 10) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(  # noqa: S310 - _check_url allows only http(s)
        url, headers={"Accept": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - user-provided app URL
            return r.status, dict(r.headers), r.read(200_000)
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read(200_000) if e.fp else b""


def _check_url(url: str) -> str:
    if not re.match(r"^https?://[\w.-]+(:\d+)?(/.*)?$", url):
        raise SDLCError("base_url must look like http://127.0.0.1:8000 or https://staging.example.com")
    return url.rstrip("/")


def _ensure_backend(
    workspace: Workspace, procs: ProcessManager, project: Project, base_url: str | None
) -> tuple[str, bool]:
    """Use base_url, or the running dev server, or start one (and report that we did)."""
    if base_url:
        return _check_url(base_url), False
    name = f"{project.slug}:backend"
    running = next((p for p in procs.procs.values() if p.name == name and p.popen.poll() is None), None)
    if running and running.url:
        return running.url, False
    info = be.run(workspace, procs, project, port=8765)
    if not info.get("healthy"):
        procs.stop(name)
        raise SDLCError(
            "could not start the backend for the test: " + " | ".join(info.get("log_tail", [])[-5:])
        )
    return str(info["url"]), True


def smoke(
    s: Session, workspace: Workspace, procs: ProcessManager, project: Project, *, base_url: str | None
) -> dict[str, Any]:
    url, started = _ensure_backend(workspace, procs, project, base_url)
    checks = []

    def check(name: str, path: str, expect: tuple[int, ...]) -> None:
        start = time.perf_counter()
        try:
            status, _, _ = _get(url + path)
            ok = status in expect
            detail = f"HTTP {status}"
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            ok, detail = False, f"unreachable: {exc}"
        checks.append(
            {
                "check": name,
                "path": path,
                "ok": ok,
                "detail": detail,
                "ms": round((time.perf_counter() - start) * 1000, 1),
            }
        )

    check("liveness", "/healthz", (200,))
    check("readiness (database)", "/readyz", (200,))
    eps = list(
        s.scalars(
            select(ApiEndpoint).where(ApiEndpoint.project_id == project.id, ApiEndpoint.method == "GET")
        )
    )
    for ep in sorted(eps, key=lambda e: e.path):
        if "{" in ep.path or ep.path in ("/healthz", "/readyz", "/metrics"):
            continue
        if ep.auth_required or ep.roles:
            check(f"{ep.path} rejects anonymous", ep.path, (401, 403))
        else:
            check(f"{ep.path} responds", ep.path, (200,))
    if started:
        procs.stop(f"{project.slug}:backend")
    ok = all(c["ok"] for c in checks)
    failures = [{"test": c["check"], "message": c["detail"]} for c in checks if not c["ok"]]
    result: dict[str, Any] = {
        "ok": ok,
        "target": url,
        "checks": checks,
        "results": {
            "total": len(checks),
            "passed": len(checks) - len(failures),
            "failed": len(failures),
            "errors": 0,
            "skipped": 0,
            "failures": failures,
        },
    }
    if any(c["detail"] == "HTTP 500" for c in checks):
        result["hint"] = (
            "Some endpoints return 500. A common cause is a database that has not been migrated: "
            "check db_migration_status and run db_migrate, then read backend_logs."
        )
    return _record(s, project, kind="smoke", tool="sdlc-forge", result=result)


LOAD_SCRIPT = '''\
"""Small async load generator (generated by SDLC Forge). Prints JSON metrics."""
import asyncio, json, statistics, sys, time

import httpx

url, users, duration = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])
token = sys.argv[4] if len(sys.argv) > 4 and sys.argv[4] else None
headers = {"Authorization": f"Bearer {token}"} if token else {}
latencies, errors, statuses = [], 0, {}

async def user(client, stop):
    global errors
    while time.perf_counter() < stop:
        start = time.perf_counter()
        try:
            r = await client.get(url, headers=headers)
            statuses[r.status_code] = statuses.get(r.status_code, 0) + 1
            if r.status_code >= 400:
                errors += 1
        except httpx.HTTPError:
            errors += 1
        latencies.append((time.perf_counter() - start) * 1000)

async def main():
    limits = httpx.Limits(max_connections=users, max_keepalive_connections=users)
    async with httpx.AsyncClient(timeout=10, limits=limits) as client:
        await client.get(url, headers=headers)  # warm-up
        stop = time.perf_counter() + duration
        await asyncio.gather(*(user(client, stop) for _ in range(users)))

started = time.perf_counter()
asyncio.run(main())
elapsed = time.perf_counter() - started
lat = sorted(latencies) or [0.0]
pct = lambda p: lat[min(len(lat) - 1, int(round(p / 100 * (len(lat) - 1))))]
print(json.dumps({"requests": len(latencies), "errors": errors,
                  "error_rate_percent": round(100 * errors / max(1, len(latencies)), 2),
                  "rps": round(len(latencies) / max(elapsed, 0.001), 1),
                  "p50_ms": round(pct(50), 1), "p95_ms": round(pct(95), 1), "p99_ms": round(pct(99), 1),
                  "max_ms": round(lat[-1], 1), "mean_ms": round(statistics.fmean(lat), 1),
                  "statuses": statuses}))
'''


async def perf(
    s: Session,
    workspace: Workspace,
    runner: Runner,
    procs: ProcessManager,
    project: Project,
    *,
    path: str,
    users: int,
    duration_seconds: float,
    target_p95_ms: float,
    max_error_rate_percent: float,
    base_url: str | None,
) -> dict[str, Any]:
    if not re.match(r"^/[\w/.\-?=&%]*$", path):
        raise SDLCError("path must be an API path like /api/v1/products")
    if not 1 <= users <= 500 or not 1 <= duration_seconds <= 600:
        raise SDLCError("users must be 1-500 and duration_seconds 1-600")
    py = be._require_venv(workspace, project)
    url, started = _ensure_backend(workspace, procs, project, base_url)
    script = workspace.project_path(project.slug, ".sdlc/scripts/load_test.py")
    workspace.write_text(script, LOAD_SCRIPT)
    try:
        res = await runner.run(
            [str(py), str(script), url + path, str(users), str(duration_seconds)],
            cwd=be.backend_dir(workspace, project),
            timeout=duration_seconds + 120,
        )
    finally:
        if started:
            procs.stop(f"{project.slug}:backend")
    if not res.ok:
        return {"ok": False, "error": "load test failed to run", **be._brief(res)}
    metrics = json.loads(res.stdout.strip().splitlines()[-1])
    ok = metrics["p95_ms"] <= target_p95_ms and metrics["error_rate_percent"] <= max_error_rate_percent
    failures = (
        []
        if ok
        else [
            {
                "test": f"GET {path}",
                "message": f"p95 {metrics['p95_ms']} ms (target {target_p95_ms}), errors "
                f"{metrics['error_rate_percent']}% (max {max_error_rate_percent}%)",
            }
        ]
    )
    result = {
        "ok": ok,
        "target": url + path,
        "metrics": {
            **metrics,
            "users": users,
            "duration_seconds": duration_seconds,
            "target_p95_ms": target_p95_ms,
        },
        "results": {
            "total": 1,
            "passed": int(ok),
            "failed": int(not ok),
            "errors": 0,
            "skipped": 0,
            "failures": failures,
        },
        "note": "Single-machine load test against the given server; for production-like numbers run it "
        "against staging.",
    }
    return _record(s, project, kind="perf", tool="sdlc-forge-load", result=result)


# ---- defects --------------------------------------------------------------------------------------


def defect_create(
    s: Session,
    project: Project,
    *,
    title: str,
    severity: str,
    priority: str,
    steps: str,
    expected: str,
    actual: str,
    environment: str | None,
    story_key: str | None,
    test_name: str | None,
) -> dict[str, Any]:
    if severity not in SEVERITIES:
        raise SDLCError(f"severity must be one of {SEVERITIES} (see sdlc://standards/severity-matrix)")
    if story_key:
        get_by_key(s, UserStory, project, story_key)
    d = Defect(
        project_id=project.id,
        key=next_key(s, project, "BUG"),
        title=title.strip(),
        severity=severity,
        priority=priority,
        status="open",
        steps=steps,
        expected=expected,
        actual=actual,
        environment=environment,
        found_in_version=project.version,
        story_key=story_key.upper() if story_key else None,
        test_name=test_name,
    )
    s.add(d)
    s.flush()
    return to_dict(d)


def defect_update(s: Session, project: Project, key: str, changes: dict[str, Any]) -> dict[str, Any]:
    d = get_by_key(s, Defect, project, key)
    allowed = {
        "title",
        "severity",
        "priority",
        "status",
        "steps",
        "expected",
        "actual",
        "assignee",
        "fixed_in_version",
        "environment",
    }
    unknown = set(changes) - allowed
    if unknown:
        raise SDLCError(f"cannot update field(s): {', '.join(sorted(unknown))}")
    if "severity" in changes and changes["severity"] not in SEVERITIES:
        raise SDLCError(f"severity must be one of {SEVERITIES}")
    if "status" in changes and changes["status"] not in DEFECT_STATUSES:
        raise SDLCError(f"status must be one of {DEFECT_STATUSES}")
    if changes.get("status") in ("fixed", "verified") and not (
        changes.get("fixed_in_version") or d.fixed_in_version
    ):
        changes["fixed_in_version"] = project.version
    for k, v in changes.items():
        setattr(d, k, v)
    s.flush()
    return to_dict(d)


def defect_list(s: Session, project: Project, *, status: str | None, open_only: bool) -> list[dict[str, Any]]:
    stmt = select(Defect).where(Defect.project_id == project.id)
    if status:
        stmt = stmt.where(Defect.status == status)
    if open_only:
        stmt = stmt.where(Defect.status.in_(OPEN_DEFECT))
    rows = sorted(s.scalars(stmt), key=lambda d: (d.severity, d.priority, d.key))
    return [to_dict(d) for d in rows]


def defect_from_failure(
    s: Session, project: Project, *, test_run_id: str, test: str, severity: str
) -> dict[str, Any]:
    run = s.get(TestRun, test_run_id)
    if run is None or run.project_id != project.id:
        raise SDLCError(f"test run {test_run_id} not found")
    failure = next((f for f in run.failures if f.get("test") == test or test in str(f.get("test"))), None)
    if failure is None:
        raise SDLCError(f"test {test!r} did not fail in run {test_run_id}")
    return defect_create(
        s,
        project,
        title=f"Failing test: {failure['test']}"[:300],
        severity=severity,
        priority="P2",
        steps=f"Run the {run.kind} tests ({run.tool}); see test {failure['test']}.",
        expected="The test passes.",
        actual=f"{failure.get('message', '')}\n\n{failure.get('detail', '')}"[:4000],
        environment="test",
        story_key=None,
        test_name=str(failure["test"])[:500],
    )


# ---- documents & acceptance stubs --------------------------------------------------------------------


def test_plan(s: Session, workspace: Workspace, project: Project, *, coverage_min: int) -> dict[str, Any]:
    reqs = list(
        s.scalars(
            select(Requirement)
            .where(Requirement.project_id == project.id, Requirement.status != "rejected")
            .order_by(Requirement.key)
        )
    )
    stories = list(
        s.scalars(select(UserStory).where(UserStory.project_id == project.id).order_by(UserStory.key))
    )
    ctx = {
        "project": project,
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
        "functional": [r for r in reqs if r.type == "functional"],
        "nfrs": [r for r in reqs if r.type == "non_functional"],
        "stories": stories,
        "coverage_min": coverage_min,
        "backend": bool(be.backend_state(project).get("scaffolded")),
        "frontend": bool(fe.state(project).get("scaffolded")),
    }
    content = render("docs/test_plan.md.j2", **ctx)
    res = workspace.write_text(workspace.project_path(project.slug, "docs/test-plan.md"), content)
    return {"file": res.path, "changed": res.changed, "stories": len(stories), "requirements": len(reqs)}


def uat_checklist(
    s: Session, workspace: Workspace, project: Project, *, version: str | None
) -> dict[str, Any]:
    stories = list(
        s.scalars(
            select(UserStory)
            .where(UserStory.project_id == project.id, UserStory.status.in_(["done", "in_review"]))
            .order_by(UserStory.key)
        )
    )
    content = render(
        "docs/uat.md.j2",
        project=project,
        stories=stories,
        version=version or project.version,
        generated_at=datetime.now(UTC).strftime("%Y-%m-%d"),
    )
    res = workspace.write_text(
        workspace.project_path(project.slug, f"docs/uat-{version or project.version}.md"), content
    )
    return {
        "file": res.path,
        "stories": len(stories),
        "note": "Give this to the client. Their signed copy is the UAT sign-off the release gate asks for.",
    }


def acceptance_stubs(s: Session, workspace: Workspace, project: Project, story_key: str) -> dict[str, Any]:
    be.require_scaffold(project)
    st = get_by_key(s, UserStory, project, story_key)
    if not st.acceptance_criteria:
        raise SDLCError(f"{st.key} has no acceptance criteria")
    name = st.key.lower().replace("-", "_")
    path = workspace.project_path(project.slug, f"backend/tests/acceptance/test_{name}.py")
    if path.exists():
        raise SDLCError(f"{workspace.relative(path)} already exists; it is yours to edit")
    lines = [
        f'"""Acceptance tests for {st.key}: {st.title}.',
        "",
        f"As a {st.as_a}, I want {st.i_want}, so that {st.so_that}.",
        "Created by SDLC Forge from the story's Gherkin criteria; implement each test, then remove the skip.",
        '"""',
        "",
        "import pytest",
        "from fastapi.testclient import TestClient",
        "from sqlalchemy.orm import Session",
        "",
    ]
    for i, crit in enumerate(st.acceptance_criteria, 1):
        lines += [
            "",
            f'@pytest.mark.skip(reason="TODO: implement acceptance test for {st.key} criterion {i}")',
            f"def test_{name}_criterion_{i}(",
            "    client: TestClient, db: Session, auth_headers: dict[str, str]",
            ") -> None:",
            f'    """{crit.replace(chr(34) * 3, "")}"""',
            "    raise NotImplementedError",
            "",
        ]
    workspace.write_text(path, "\n".join(lines))
    init = path.parent / "__init__.py"
    if not init.exists():
        workspace.write_text(init, "")
    return {"file": workspace.relative(path), "tests": len(st.acceptance_criteria)}
