"""Requirements to design: one design proposal (data model, API, UX) linked to stories, checked as a whole and
applied in one step, and story-level traceability (story -> endpoints, screens, tests).

The agent writes the proposal from the requirements and stories; the server checks it against everything it
knows (rules, roles, required fields, coverage of the must-have stories) before anything is stored."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import Project, UserStory
from sdlc_forge.services import api, datamodel, ux

PARTS = ("entities", "crud", "endpoints", "personas", "screens", "journeys", "theme")
ACTIVE = ("backlog", "ready", "in_progress", "in_review", "done")

EXAMPLE: dict[str, Any] = {
    "entities": [
        {
            "name": "Product",
            "fields": [
                {"name": "name", "type": "string", "max_length": 120, "required": True, "unique": True},
                {"name": "price", "type": "decimal", "required": True, "min": 0},
            ],
        }
    ],
    "crud": [
        {
            "entity": "Product",
            "operations": ["list", "get"],
            "auth_required": False,
            "stories": ["STORY-001"],
        }
    ],
    "endpoints": [
        {
            "method": "GET",
            "path": "/api/v1/reports/daily",
            "summary": "Daily takings",
            "roles": ["admin"],
            "stories": ["STORY-004"],
        }
    ],
    "personas": [{"name": "shopper", "role": "customer", "goals": ["Order bread for the weekend"]}],
    "screens": [{"name": "menu", "type": "catalogue", "entity": "Product", "stories": ["STORY-001"]}],
    "journeys": [{"name": "order", "persona": "shopper", "steps": [{"screen": "menu"}]}],
    "theme": {"brand": "#c8763a", "font": "humanist"},
}


def schema() -> dict[str, Any]:
    """The proposal format, for the agent."""
    return {
        "format": {
            "entities": "data_model_define entities (fields, relations, rules, workflow, computed, checks)",
            "crud": "api_crud_design calls: entity, operations (default all plus workflow transitions), "
            "auth_required, roles, base_path, stories",
            "endpoints": "api_design endpoints (method, path, summary, roles, ...) plus stories",
            "personas": "ux_personas_define items",
            "screens": "ux_screens_define items; stories = the story keys each screen serves",
            "journeys": "ux_journeys_define items",
            "theme": "brand, accent, font, radius, density, mode",
            "replace": "true replaces the whole data model, API and UX with the proposal (default: merge)",
        },
        "rules": [
            "Link every endpoint and screen to the story keys it serves (stories) so coverage can be traced.",
            "Every MUST story needs at least one endpoint, and a screen when the project has a frontend.",
            "Apply with dry_run=true first; nothing is stored while there are errors.",
        ],
        "example": EXAMPLE,
    }


def _story_keys(s: Session, p: Project) -> dict[str, UserStory]:
    rows = s.scalars(select(UserStory).where(UserStory.project_id == p.id).order_by(UserStory.key))
    return {st.key: st for st in rows}


def _check_stories(refs: list[tuple[str, list[str]]], known: dict[str, UserStory]) -> list[dict[str, Any]]:
    return [
        {"severity": "error", "rule": "unknown-story", "where": where, "message": f"no story {k}"}
        for where, keys in refs
        for k in keys
        if k.upper() not in known
    ]


def apply(
    s: Session, workspace: Workspace, p: Project, proposal: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    """Check the whole proposal and store it when it has no errors and dry_run is false."""
    unknown = sorted(set(proposal) - {*PARTS, "replace"})
    if unknown:
        raise SDLCError(f"unknown proposal parts: {', '.join(unknown)} (expected {', '.join(PARTS)})")
    replace = bool(proposal.get("replace", False))
    known = _story_keys(s, p)
    refs = [
        *((f"crud {c.get('entity')}", list(c.get("stories") or [])) for c in proposal.get("crud") or []),
        *(
            (f"{e.get('method', '').upper()} {e.get('path')}", list(e.get("stories") or []))
            for e in proposal.get("endpoints") or []
        ),
        *((f"screen {x.get('name')}", list(x.get("stories") or [])) for x in proposal.get("screens") or []),
    ]
    issues = _check_stories(refs, known)

    changes: dict[str, Any] = {}
    savepoint = s.begin_nested()
    try:
        if proposal.get("entities") is not None:
            changes["entities"] = datamodel.upsert_entities(s, p, list(proposal["entities"]), replace=replace)
        specs: list[dict[str, Any]] = []
        for c in proposal.get("crud") or []:
            specs += api.crud_specs(
                s,
                p,
                entity=str(c.get("entity", "")),
                base_path=c.get("base_path"),
                auth_required=bool(c.get("auth_required", True)),
                roles=c.get("roles"),
                component=c.get("component"),
                requirement_keys=[*(c.get("requirement_keys") or []), *(c.get("stories") or [])],
                operations=list(
                    c.get("operations") or ["list", "create", "get", "update", "delete", "transitions"]
                ),
            )
        for e in proposal.get("endpoints") or []:
            spec = {k: v for k, v in e.items() if k != "stories"}
            spec["requirement_keys"] = [*(e.get("requirement_keys") or []), *(e.get("stories") or [])]
            specs.append(spec)
        if specs or (replace and "crud" in proposal):
            changes["endpoints"] = api.upsert_endpoints(s, p, specs, replace=replace)
        for kind in ("personas", "screens", "journeys"):
            if proposal.get(kind) is not None:
                out = ux.define(s, p, kind, list(proposal[kind]), replace)
                changes[kind] = {k: out[k] for k in ("created", "updated", "removed") if k in out}
        if proposal.get("theme"):
            theme = ux.set_theme(s, p, dict(proposal["theme"]))
            changes["theme"] = {"adjusted": theme.get("adjusted", [])}

        model = datamodel.validate(s, p)
        api_lint = api.lint(s, p)
        ux_review = ux.review(s, p)
        cov = coverage(s, workspace, p)
    except SDLCError as exc:
        savepoint.rollback()
        return {"applied": False, "dry_run": dry_run, "error": str(exc)}

    for source, report in (("data model", model), ("api", api_lint), ("ux", ux_review)):
        for i in report.get("issues", []):
            issues.append({**i, "source": source})
    issues += [
        {
            "severity": "error",
            "rule": g["type"],
            "where": g["story"],
            "message": g["message"],
            "source": "coverage",
        }
        for g in cov["gaps"]
        if g["blocking_design"]
    ]
    errors = [i for i in issues if i["severity"] == "error"]
    applied = not dry_run and not errors
    if applied:
        savepoint.commit()
        files = {
            "openapi": api.write_openapi(s, workspace, p, dry_run=False).get("path"),
            **ux.document(s, workspace, p),
        }
    else:
        savepoint.rollback()
        files = {}
    counts = {sev: sum(1 for i in issues if i["severity"] == sev) for sev in ("error", "warning", "info")}
    return {
        "applied": applied,
        "dry_run": dry_run,
        "changes": changes,
        "counts": counts,
        "issues": issues,
        "coverage": cov["summary"],
        "files": files,
        "next": (
            "fix the errors and apply again"
            if errors
            else "apply with dry_run=false"
            if dry_run
            else "backend_generate and frontend_generate build the app from the stored design"
        ),
    }


# ---- traceability ------------------------------------------------------------------------------------------

_SKIP = re.compile(r"pytest\.skip\(|@pytest\.mark\.skip|test\.skip\(|test\.fixme\(|\bit\.skip\(")


def _test_files(workspace: Workspace, p: Project) -> list[tuple[str, str]]:
    root = Path(workspace.project_dir(p.slug))
    found = []
    for pattern in (
        "backend/tests/**/*.py",
        "backend/tests/**/*.ts",
        "backend/**/tests/**/*.py",
        "frontend/e2e/**/*.ts",
        "frontend/src/**/*.test.tsx",
        "tests/**/*",
    ):
        for f in root.glob(pattern):
            if f.is_file() and "node_modules" not in f.parts and ".venv" not in f.parts:
                try:
                    found.append(
                        (f.relative_to(root).as_posix(), f.read_text(encoding="utf-8", errors="ignore"))
                    )
                except OSError:
                    continue
    return sorted(set(found))


_TEST = re.compile(r"^\s*(?:async\s+)?def\s+test_|^\s*(?:test|it)\(", re.MULTILINE)


def _only_stubs(text: str) -> bool:
    """Every test in the file is skipped (generated stubs not written yet)."""
    return len(_SKIP.findall(text)) >= max(1, len(_TEST.findall(text)))


def _mentions(text: str, key: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9]){key.replace('-', '[-_]')}(?![0-9])", text, re.IGNORECASE) is not None


def coverage(s: Session, workspace: Workspace | None, p: Project) -> dict[str, Any]:
    """Story -> endpoints, screens and tests. A test counts when a test file names the story key (e.g.
    STORY-001 or story_001) and is not only skipped stubs."""
    stories = _story_keys(s, p)
    endpoints = api.list_endpoints(s, p)
    screens = ux.get(s, p)["screens"]
    has_frontend = bool(((p.stack or {}).get("frontend") or {}).get("framework"))
    files = _test_files(workspace, p) if workspace else []
    rows, gaps = [], []
    for key, st in stories.items():
        req_keys = {r.key for r in st.requirements}
        eps = [
            f"{e['method']} {e['path']}"
            for e in endpoints
            if key in e.get("requirement_keys", []) or req_keys & set(e.get("requirement_keys", []))
        ]
        scr = [x["name"] for x in screens if key in [k.upper() for k in x.get("stories") or []]]
        tests: list[str] = []
        stubs: list[str] = []
        for path, text in files:
            if _mentions(f"{path}\n{text}", key):
                (stubs if _only_stubs(text) else tests).append(path)
        row = {
            "story": key,
            "title": st.title,
            "priority": st.priority,
            "status": st.status,
            "endpoints": eps,
            "screens": scr,
            "tests": tests,
            "test_stubs": stubs,
        }
        rows.append(row)
        if st.priority != "must" or st.status not in ACTIVE:
            continue
        if not eps:
            gaps.append(_gap(key, "story-without-endpoint", "no endpoint serves this must-have story", True))
        if has_frontend and not scr:
            gaps.append(_gap(key, "story-without-screen", "no screen serves this must-have story", True))
        if not tests:
            gaps.append(
                _gap(key, "story-without-test", "no test names this story (write acceptance tests)", False)
            )
    must = [r for r in rows if r["priority"] == "must" and r["status"] in ACTIVE]
    traced = [r for r in must if r["endpoints"] and (r["screens"] or not has_frontend)]
    tested = [r for r in must if r["tests"]]
    return {
        "summary": {
            "stories": len(rows),
            "must": len(must),
            "must_designed": len(traced),
            "must_tested": len(tested),
            "frontend": has_frontend,
        },
        "rows": rows,
        "gaps": gaps,
    }


def _gap(story: str, kind: str, message: str, blocking_design: bool) -> dict[str, Any]:
    return {"type": kind, "story": story, "message": message, "blocking_design": blocking_design}


def document(s: Session, workspace: Workspace, p: Project) -> dict[str, Any]:
    """Write docs/traceability-stories.md: story -> endpoints, screens and tests."""
    cov = coverage(s, workspace, p)
    lines = [
        f"# Story traceability: {p.name}",
        "",
        "Generated by SDLC Forge. Each story with the endpoints, screens and tests that serve it.",
        "",
        "| Story | Priority | Status | Endpoints | Screens | Tests |",
        "|---|---|---|---|---|---|",
    ]
    for r in cov["rows"]:
        tests = ", ".join(f"`{t}`" for t in r["tests"]) or ("stubs only" if r["test_stubs"] else "-")
        lines.append(
            f"| {r['story']} {r['title']} | {r['priority']} | {r['status']} | "
            f"{'<br>'.join(f'`{e}`' for e in r['endpoints']) or '-'} | "
            f"{', '.join(r['screens']) or '-'} | {tests} |"
        )
    lines += ["", "## Gaps", ""]
    lines += [f"- **{g['story']}** {g['message']}" for g in cov["gaps"]] or ["None."]
    path = workspace.project_path(p.slug, "docs/traceability-stories.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {**cov, "file": workspace.relative(path)}
