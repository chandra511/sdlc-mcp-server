"""Acceptance tests from acceptance criteria.

For each Given/When/Then criterion of a story the agent writes one or more executable scenarios: API steps
(sign in as a role, call an endpoint, expect a status and a body, save values) or UI steps (open a page,
fill a form, click, expect text). The server checks them against the designed endpoints, the roles and the
story's criteria, generates Playwright specs (frontend/e2e/acceptance/<story>.spec.ts), runs them against a
fresh seeded backend and records the result per story. The release gate requires them to pass."""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from importlib import resources
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.runner import Runner
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import AcceptanceSpec, Project, TestRun, UserStory
from sdlc_forge.services import api, ux
from sdlc_forge.services import backend as be
from sdlc_forge.services.common import get_by_key

KINDS = ("api", "ui")
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
API_KEYS = {"as", "request", "body", "status", "json", "save"}
UI_KEYS = {"as", "open", "click", "fill", "check", "see", "not_see", "url"}
BUILTINS = {"stamp", "today", "tomorrow", "yesterday"}
VAR_RE = re.compile(r"\{([\w+-]+)\}")
NAME_RE = re.compile(r"^[A-Za-z0-9][\w .,'()/-]{0,119}$")
DIR = "frontend/e2e/acceptance"
ACTIVE = ("backlog", "ready", "in_progress", "in_review", "done")


def _vars(value: Any) -> set[str]:
    if isinstance(value, str):
        return set(VAR_RE.findall(value))
    if isinstance(value, list):
        return set().union(*(_vars(v) for v in value)) if value else set()
    if isinstance(value, dict):
        return set().union(*(_vars(v) for v in value.values())) if value else set()
    return set()


def _builtin(name: str) -> bool:
    return name in BUILTINS or re.fullmatch(r"today[+-]\d+", name) is not None


def _route_re(path: str) -> re.Pattern[str]:
    return re.compile("^" + re.sub(r"\\\{[^/]+?\\\}", "[^/]+", re.escape(path)) + "$")


class _Ctx:
    def __init__(self, s: Session, p: Project) -> None:
        self.endpoints = [(e["method"], e["path"], _route_re(e["path"])) for e in api.list_endpoints(s, p)]
        self.roles = set(ux._Ctx(s, p).roles) | {"visitor"}

    def endpoint(self, method: str, path: str) -> bool:
        concrete = VAR_RE.sub("x", path.split("?")[0])
        return any(m == method and rx.match(concrete) for m, _, rx in self.endpoints)


def _issue(sev: str, rule: str, where: str, msg: str) -> dict[str, Any]:
    return {"severity": sev, "rule": rule, "where": where, "message": msg}


def norm_scenario(sc: dict[str, Any], criteria: int) -> dict[str, Any]:
    name = str(sc.get("name", "")).strip()
    if not NAME_RE.match(name):
        raise SDLCError(f"scenario name {name!r}: 1-120 letters, digits, spaces and simple punctuation")
    kind = str(sc.get("kind", "api"))
    if kind not in KINDS:
        raise SDLCError(f"scenario {name!r}: kind must be api or ui")
    criterion = int(sc.get("criterion", 0) or 0)
    if not 1 <= criterion <= max(criteria, 1):
        raise SDLCError(
            f"scenario {name!r}: criterion must be 1..{criteria} (the story's criteria, in order)"
        )
    steps = list(sc.get("steps") or [])
    if not steps:
        raise SDLCError(f"scenario {name!r} has no steps")
    allowed = API_KEYS if kind == "api" else UI_KEYS
    for i, step in enumerate(steps, 1):
        if not isinstance(step, dict) or not step:
            raise SDLCError(f"scenario {name!r} step {i} must be an object")
        extra = set(step) - allowed
        if extra:
            raise SDLCError(
                f"scenario {name!r} step {i}: {', '.join(sorted(extra))} not allowed in {kind} steps "
                f"(allowed: {', '.join(sorted(allowed))})"
            )
    return {"name": name, "kind": kind, "criterion": criterion, "steps": steps}


def check(ctx: _Ctx, story: str, sc: dict[str, Any]) -> list[dict[str, Any]]:
    """Endpoints that exist, known roles, variables saved before they are used."""
    where = f"{story} {sc['name']}"
    issues: list[dict[str, Any]] = []
    saved: set[str] = set()
    signed = False
    for i, step in enumerate(sc["steps"], 1):
        at = f"{where} step {i}"
        if "as" in step:
            signed = True
            if step["as"] not in ctx.roles:
                issues.append(_issue("error", "unknown-role", at, f"no role {step['as']!r} (or 'visitor')"))
        for name in _vars(step) - saved:
            if not _builtin(name):
                issues.append(
                    _issue("error", "unknown-variable", at, f"{{{name}}} is not saved by an earlier step")
                )
        if "request" in step:
            parts = str(step["request"]).split()
            if len(parts) != 2 or parts[0].upper() not in METHODS or not parts[1].startswith("/"):
                issues.append(
                    _issue("error", "bad-request", at, "request must look like 'POST /api/v1/orders'")
                )
            elif not ctx.endpoint(parts[0].upper(), parts[1]):
                issues.append(
                    _issue("error", "unknown-endpoint", at, f"{step['request']} is not in the API design")
                )
            elif parts[0] != parts[0].upper():
                issues.append(_issue("error", "bad-request", at, "write the method in capitals"))
        if "status" in step and not (isinstance(step["status"], int) and 100 <= step["status"] <= 599):
            issues.append(_issue("error", "bad-status", at, "status must be an HTTP status code"))
        for name in (step.get("save") or {}) if isinstance(step.get("save"), dict) else []:
            saved.add(name)
        if "save" in step and not isinstance(step["save"], dict):
            issues.append(_issue("error", "bad-save", at, "save maps a variable name to a response path"))
    has_check = any(
        k in step for step in sc["steps"] for k in ("status", "json", "see", "not_see", "url", "save")
    )
    if not has_check:
        issues.append(
            _issue("error", "no-expectation", where, "the scenario checks nothing (status, json, see)")
        )
    if not signed:
        issues.append(
            _issue("info", "no-sign-in", where, "runs as a visitor; add {'as': '<role>'} to sign in")
        )
    return issues


def _spec(s: Session, p: Project, story: str) -> AcceptanceSpec | None:
    return s.scalar(
        select(AcceptanceSpec).where(AcceptanceSpec.project_id == p.id, AcceptanceSpec.story_key == story)
    )


def define(
    s: Session, p: Project, story: str, scenarios: list[dict[str, Any]], replace: bool
) -> dict[str, Any]:
    st = get_by_key(s, UserStory, p, story)
    if not st.acceptance_criteria:
        raise SDLCError(f"{st.key} has no acceptance criteria to test; add them with story_update")
    clean = [norm_scenario(sc, len(st.acceptance_criteria)) for sc in scenarios]
    names = [c["name"] for c in clean]
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise SDLCError(f"scenario listed twice: {', '.join(dupes)}")
    row = _spec(s, p, st.key)
    if row is None:
        row = AcceptanceSpec(project_id=p.id, story_key=st.key, scenarios=[])
        s.add(row)
    current = {} if replace else {sc["name"]: sc for sc in row.scenarios}
    created = [c["name"] for c in clean if c["name"] not in current]
    for c in clean:
        current[c["name"]] = c
    row.scenarios = sorted(current.values(), key=lambda x: (x["criterion"], x["name"]))
    s.flush()
    return {"story": st.key, "created": created, "scenarios": len(row.scenarios), "review": review(s, p)}


def remove(s: Session, p: Project, story: str, name: str | None) -> dict[str, Any]:
    row = _spec(s, p, story.upper())
    if row is None:
        raise SDLCError(f"{story} has no acceptance scenarios")
    if name is None:
        s.delete(row)
    else:
        left = [sc for sc in row.scenarios if sc["name"] != name]
        if len(left) == len(row.scenarios):
            raise SDLCError(f"{story} has no scenario {name!r}")
        row.scenarios = left
    s.flush()
    return {"removed": name or "all", "review": review(s, p)}


def specs(s: Session, p: Project) -> dict[str, list[dict[str, Any]]]:
    rows = s.scalars(select(AcceptanceSpec).where(AcceptanceSpec.project_id == p.id))
    return {r.story_key: list(r.scenarios) for r in sorted(rows, key=lambda r: r.story_key)}


def review(s: Session, p: Project) -> dict[str, Any]:
    ctx = _Ctx(s, p)
    stories = {st.key: st for st in s.scalars(select(UserStory).where(UserStory.project_id == p.id))}
    defined = specs(s, p)
    issues: list[dict[str, Any]] = []
    for key, scs in defined.items():
        st = stories.get(key)
        if st is None:
            issues.append(_issue("error", "unknown-story", key, "the story no longer exists"))
            continue
        for sc in scs:
            issues += check(ctx, key, sc)
            if sc["criterion"] > len(st.acceptance_criteria):
                issues.append(
                    _issue("error", "unknown-criterion", f"{key} {sc['name']}", "criterion removed")
                )
    for key, st in sorted(stories.items()):
        if st.priority != "must" or st.status not in ACTIVE or not st.acceptance_criteria:
            continue
        covered = {sc["criterion"] for sc in defined.get(key, [])}
        for i, text in enumerate(st.acceptance_criteria, 1):
            if i not in covered:
                issues.append(
                    _issue(
                        "warning", "criterion-untested", key, f"criterion {i} has no scenario: {text[:120]}"
                    )
                )
    counts = {sev: sum(1 for i in issues if i["severity"] == sev) for sev in ("error", "warning", "info")}
    return {"valid": counts["error"] == 0, "counts": counts, "issues": issues}


# ---- generation -----------------------------------------------------------------------------------------


def _file(story: str) -> str:
    return f"{story.lower()}.spec.ts"


def _ts(st: UserStory, scs: list[dict[str, Any]]) -> str:
    lines = [
        f"// {st.key} {st.title}",
        f"// As a {st.as_a}, I want {st.i_want}, so that {st.so_that}.",
        "// Generated by SDLC Forge from acceptance_define; change the scenarios there, not here.",
        'import { apiScenario, uiScenario } from "./support";',
        "",
    ]
    for sc in scs:
        criterion = (
            st.acceptance_criteria[sc["criterion"] - 1]
            if sc["criterion"] <= len(st.acceptance_criteria)
            else ""
        )
        title = f"{st.key} AC{sc['criterion']} {sc['name']}"
        lines += [
            *(f"// {line}" for line in criterion.splitlines()),
            f"{'apiScenario' if sc['kind'] == 'api' else 'uiScenario'}({json.dumps(title)}, "
            f"{json.dumps(sc['steps'], indent=2)});",
            "",
        ]
    return "\n".join(lines)


def generate(s: Session, workspace: Workspace, p: Project) -> dict[str, Any]:
    root = workspace.project_dir(p.slug)
    if not (root / "frontend" / "playwright.config.ts").is_file():
        raise SDLCError("acceptance tests run with Playwright in frontend/: run frontend_scaffold first")
    rev = review(s, p)
    if not rev["valid"]:
        return {"written": [], "review": rev, "hint": "fix the errors in the scenarios first"}
    target = workspace.project_path(p.slug, DIR)
    target.mkdir(parents=True, exist_ok=True)
    support = resources.files("sdlc_forge").joinpath("templates/_acceptance/support.ts").read_text("utf-8")
    workspace.write_text(target / "support.ts", support)
    written, keep = [], {"support.ts"}
    for key, scs in specs(s, p).items():
        st = get_by_key(s, UserStory, p, key)
        if not scs:
            continue
        name = _file(key)
        keep.add(name)
        workspace.write_text(target / name, _ts(st, scs))
        written.append(workspace.relative(target / name))
    removed = []
    for old in target.glob("story-*.spec.ts"):
        if old.name not in keep:
            old.unlink()
            removed.append(workspace.relative(old))
    return {"written": written, "removed": removed, "review": rev}


# ---- running ---------------------------------------------------------------------------------------------

_TITLE = re.compile(r"(STORY-\d+) AC(\d+) (.*)$")


def _cases(junit: Path) -> list[dict[str, Any]]:
    root = ET.parse(junit).getroot()  # noqa: S314 - Playwright output from the project's own run
    out = []
    for case in root.iter("testcase"):
        m = _TITLE.search(case.get("name", ""))
        if not m:
            continue
        failure = case.find("failure")
        if failure is None:
            failure = case.find("error")
        status = (
            "skipped" if case.find("skipped") is not None else "failed" if failure is not None else "passed"
        )
        out.append(
            {
                "story": m.group(1),
                "criterion": int(m.group(2)),
                "scenario": m.group(3),
                "status": status,
                "message": (
                    (failure.get("message") or failure.text or "")[:600] if failure is not None else ""
                ),
            }
        )
    return out


async def run(
    s: Session, workspace: Workspace, runner: Runner, p: Project, *, install_browser: bool
) -> dict[str, Any]:
    gen = generate(s, workspace, p)
    if not gen["review"]["valid"]:
        return {"ok": False, **gen}
    if not specs(s, p):
        raise SDLCError("no acceptance scenarios yet: write them with acceptance_define")
    be.require_runtime(workspace, p)
    fdir = workspace.project_dir(p.slug) / "frontend"
    if not (fdir / "node_modules" / "@playwright" / "test").is_dir():
        raise SDLCError("@playwright/test is not installed: run frontend_install")
    steps = []
    if install_browser:
        res = await runner.run(["npx", "playwright", "install", "chromium"], cwd=fdir, timeout=1800)
        steps.append({"step": "playwright install chromium", **be._brief(res)})
        if not res.ok:
            return {"ok": False, "steps": steps}
    junit = fdir / "test-results" / "acceptance-junit.xml"
    junit.unlink(missing_ok=True)
    res = await runner.run(
        ["npx", "playwright", "test", "e2e/acceptance", "--reporter=list,junit"],
        cwd=fdir,
        timeout=1800,
        env={"PLAYWRIGHT_JUNIT_OUTPUT_FILE": str(junit), "PLAYWRIGHT_JUNIT_OUTPUT_NAME": str(junit)},
    )
    cases = _cases(junit) if junit.is_file() else []
    stories: dict[str, dict[str, Any]] = {}
    for c in cases:
        row = stories.setdefault(c["story"], {"passed": 0, "failed": 0, "skipped": 0, "criteria": {}})
        row[c["status"]] += 1
        crit = row["criteria"].setdefault(str(c["criterion"]), "passed")
        if c["status"] == "failed" or crit == "failed":
            row["criteria"][str(c["criterion"])] = "failed"
    failures = [
        {
            "test": f"{c['story']} AC{c['criterion']} {c['scenario']}",
            "kind": "failure",
            "message": c["message"],
        }
        for c in cases
        if c["status"] == "failed"
    ]
    ok = res.ok and bool(cases) and not failures
    record = TestRun(
        project_id=p.id,
        kind="acceptance",
        tool="playwright",
        ok=ok,
        total=len(cases),
        passed=sum(1 for c in cases if c["status"] == "passed"),
        failed=len(failures),
        errors=0,
        skipped=sum(1 for c in cases if c["status"] == "skipped"),
        duration_seconds=float(res.duration_seconds or 0),
        failures=failures[:50],
        details={"stories": stories},
    )
    s.add(record)
    s.flush()
    out: dict[str, Any] = {
        **be._brief(res),
        "ok": ok,
        "test_run_id": record.id,
        "steps": steps,
        "stories": stories,
        "results": {
            "total": len(cases),
            "passed": record.passed,
            "failed": len(failures),
            "failures": failures,
        },
        "files": gen["written"],
    }
    text = res.stdout + res.stderr
    if "Executable doesn't exist" in text:
        out["hint"] = "Playwright's browser is missing: run with install_browser=true"
    elif "no such table" in text:
        out["hint"] = "the database has no tables: create a migration first (db_migration_create)"
    return out


def latest(s: Session, p: Project) -> TestRun | None:
    return s.scalar(
        select(TestRun)
        .where(TestRun.project_id == p.id, TestRun.kind == "acceptance")
        .order_by(TestRun.created_at.desc(), TestRun.id.desc())
        .limit(1)
    )


def status(s: Session, p: Project) -> dict[str, Any]:
    """Per MUST story: scenarios for every criterion, and passing in the latest acceptance run."""
    last = latest(s, p)
    results = (last.details or {}).get("stories", {}) if last else {}
    defined = specs(s, p)
    rows, gaps = [], []
    for st in s.scalars(select(UserStory).where(UserStory.project_id == p.id).order_by(UserStory.key)):
        if st.priority != "must" or st.status not in ACTIVE or not st.acceptance_criteria:
            continue
        covered = {sc["criterion"] for sc in defined.get(st.key, [])}
        missing = [i for i in range(1, len(st.acceptance_criteria) + 1) if i not in covered]
        res = results.get(st.key)
        passing = res is not None and res["failed"] == 0 and res["passed"] > 0
        rows.append(
            {
                "story": st.key,
                "criteria": len(st.acceptance_criteria),
                "untested": missing,
                "passing": passing,
            }
        )
        if missing:
            gaps.append({"story": st.key, "message": f"criteria without a scenario: {missing}"})
        elif not passing:
            gaps.append(
                {
                    "story": st.key,
                    "message": "not run yet" if not res else f"{res['failed']} scenario(s) failing",
                }
            )
    return {
        "last_run": {"id": last.id, "ok": last.ok, "at": last.created_at.isoformat()} if last else None,
        "stories": rows,
        "gaps": gaps,
    }
