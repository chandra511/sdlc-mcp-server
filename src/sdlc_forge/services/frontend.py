"""The generated frontend: scaffold, generate the API client and entity metadata, install, build, test, run,
end-to-end tests. The frontend pack (services.packs.FRONTEND_PACKS, chosen by the stack preset) decides the
framework; everything here is shared."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.core.codegen import CodeWriter, GenFile
from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.processes import ProcessManager
from sdlc_forge.core.runner import Runner
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import ApiEndpoint, DataEntity, Project
from sdlc_forge.services import api, packs, ux
from sdlc_forge.services import backend as be
from sdlc_forge.services.packs.frontend_base import FRONTEND as FRONTEND_DIR

FRONTEND = FRONTEND_DIR


def state(project: Project) -> dict[str, Any]:
    return dict((project.stack or {}).get("frontend") or {})


def set_state(project: Project, **changes: Any) -> None:
    stack = dict(project.stack or {})
    fe = dict(stack.get("frontend") or {})
    fe.update(changes)
    stack["frontend"] = fe
    project.stack = stack


def pack(project: Project) -> packs.FrontendPack:
    """The frontend pack (framework) of a project."""
    return packs.frontend_pack(project)


def frontend_dir(workspace: Workspace, project: Project) -> Path:
    return workspace.project_path(project.slug, FRONTEND)


def _require(project: Project) -> None:
    if not state(project).get("scaffolded"):
        raise SDLCError("the frontend is not scaffolded yet; run frontend_scaffold first")


def _static(project: Project) -> list[GenFile]:
    fp = pack(project)
    bp = be.pack(project)
    return fp.static_files(fp.context(project, bp.e2e_commands(), bp.e2e_runtime_js()))


def _generated(s: Session, project: Project) -> tuple[list[GenFile], dict[str, Any]]:
    entities = list(
        s.scalars(select(DataEntity).where(DataEntity.project_id == project.id).order_by(DataEntity.name))
    )
    endpoints = list(s.scalars(select(ApiEndpoint).where(ApiEndpoint.project_id == project.id)))
    auth = be.backend_state(project).get("auth") == "jwt"
    user = next((e for e in entities if e.name == "User"), None)
    role = next((f for f in user.fields if f["name"] == "role"), None) if user else None
    default_role = None
    if role:
        default_role = role.get("default") or (role.get("enum_values") or [None])[0]
    design = packs.FrontendDesign(
        project=project,
        spec=api.build_openapi(s, project),
        entities=entities,
        endpoints=endpoints,
        auth=auth,
        default_role=default_role,
        screens=ux.screens_meta(s, project),
        theme_css=ux.theme_css(ux.get(s, project)["theme"]),
    )
    return pack(project).design_files(design)


def scaffold(
    s: Session, workspace: Workspace, project: Project, *, dry_run: bool, force: bool
) -> dict[str, Any]:
    if not be.backend_state(project).get("scaffolded"):
        raise SDLCError("scaffold the backend first (backend_scaffold): the frontend is built on its API")
    fp = pack(project)
    gen, summary = _generated(s, project)
    report = CodeWriter(workspace, project.slug).write(_static(project) + gen, dry_run=dry_run, force=force)
    if not dry_run:
        set_state(project, scaffolded=True, framework=fp.scaffold_name)
    return {
        "files": report.as_dict(include_diffs=dry_run),
        "generated": summary,
        "pack": fp.describe(),
        "next_steps": ["frontend_install", "frontend_test", "frontend_build", "frontend_run"],
    }


def generate(
    s: Session, workspace: Workspace, project: Project, *, dry_run: bool, force: bool
) -> dict[str, Any]:
    _require(project)
    gen, summary = _generated(s, project)
    report = CodeWriter(workspace, project.slug).write(_static(project) + gen, dry_run=dry_run, force=force)
    return {**report.as_dict(include_diffs=dry_run), "generated": summary}


def add_page(
    workspace: Workspace, project: Project, *, name: str, route: str, title: str, auth_required: bool
) -> dict[str, Any]:
    _require(project)
    return pack(project).add_page(
        workspace, project, name=name, route=route, title=title, auth_required=auth_required
    )


# ---- npm commands ----------------------------------------------------------------------------


async def _npm(
    workspace: Workspace,
    runner: Runner,
    project: Project,
    args: list[str],
    *,
    timeout: float,
    env: dict[str, str] | None = None,
) -> Any:
    _require(project)
    return await runner.run(["npm", *args], cwd=frontend_dir(workspace, project), timeout=timeout, env=env)


def _require_modules(workspace: Workspace, project: Project) -> None:
    if not (frontend_dir(workspace, project) / "node_modules").is_dir():
        raise SDLCError("frontend dependencies are not installed; run frontend_install first")


async def install(workspace: Workspace, runner: Runner, project: Project) -> dict[str, Any]:
    res = await _npm(workspace, runner, project, ["install", "--no-audit", "--no-fund"], timeout=1800)
    return {"ok": res.ok, **be._brief(res)}


async def build(workspace: Workspace, runner: Runner, project: Project) -> dict[str, Any]:
    _require_modules(workspace, project)
    res = await _npm(workspace, runner, project, ["run", "build"], timeout=900)
    out: dict[str, Any] = {"ok": res.ok, **be._brief(res)}
    build_dir = pack(project).build_dir
    dist = frontend_dir(workspace, project) / build_dir
    if res.ok and dist.is_dir():
        files = [p for p in dist.rglob("*") if p.is_file() and "cache" not in p.relative_to(dist).parts]
        out["dist"] = {"dir": build_dir, "files": len(files), "bytes": sum(p.stat().st_size for p in files)}
    return out


async def lint(workspace: Workspace, runner: Runner, project: Project) -> dict[str, Any]:
    _require_modules(workspace, project)
    res = await _npm(workspace, runner, project, ["run", "lint"], timeout=600)
    problems = re.search(r"(\d+) problems? \((\d+) errors?, (\d+) warnings?\)", res.stdout)
    return {"ok": res.ok, "problems": int(problems.group(1)) if problems else 0, **be._brief(res)}


async def test(workspace: Workspace, runner: Runner, project: Project) -> dict[str, Any]:
    _require_modules(workspace, project)
    reports = workspace.project_path(project.slug, ".sdlc/reports")
    reports.mkdir(parents=True, exist_ok=True)
    junit = reports / "frontend-junit.xml"
    junit.unlink(missing_ok=True)
    res = await _npm(
        workspace,
        runner,
        project,
        [
            "exec",
            "--",
            "vitest",
            "run",
            "--reporter=default",
            "--reporter=junit",
            f"--outputFile.junit={junit}",
        ],
        timeout=900,
    )
    out: dict[str, Any] = {
        "ok": res.ok,
        "exit_code": res.exit_code,
        "run_id": res.run_id,
        "duration_seconds": round(res.duration_seconds, 1),
    }
    if junit.is_file():
        out["results"] = be.parse_junit(junit)
        out["junit_report"] = workspace.relative(junit)
    else:
        out["output_tail"] = (res.stdout + res.stderr).strip().splitlines()[-30:]
    return out


async def e2e(
    workspace: Workspace, runner: Runner, project: Project, *, install_browser: bool
) -> dict[str, Any]:
    _require_modules(workspace, project)
    be.require_runtime(workspace, project)
    steps = []
    if install_browser:
        res = await runner.run(
            ["npx", "playwright", "install", "chromium"], cwd=frontend_dir(workspace, project), timeout=1800
        )
        steps.append({"step": "playwright install chromium", **be._brief(res)})
        if not res.ok:
            return {"ok": False, "steps": steps}
    res = await runner.run(
        ["npx", "playwright", "test", "e2e/app.spec.ts"], cwd=frontend_dir(workspace, project), timeout=1200
    )
    out: dict[str, Any] = {"ok": res.ok, "steps": steps, **be._brief(res)}
    junit = frontend_dir(workspace, project) / "test-results" / "e2e-junit.xml"
    if junit.is_file():
        out["results"] = be.parse_junit(junit)
    return out


async def ux_audit(
    workspace: Workspace, runner: Runner, project: Project, *, install_browser: bool
) -> dict[str, Any]:
    """Run e2e/screens.spec.ts: every designed screen checked with axe-core (WCAG 2.1 AA) and screenshotted
    to docs/ux/screenshots/, signed in with the seeded demo account of a role that may use it."""
    import json

    _require_modules(workspace, project)
    be.require_runtime(workspace, project)
    fdir = frontend_dir(workspace, project)
    if not (fdir / "e2e" / "screens.spec.ts").is_file():
        raise SDLCError("the frontend has no e2e/screens.spec.ts yet: run frontend_generate first")
    if not (fdir / "node_modules" / "@axe-core" / "playwright").is_dir():
        raise SDLCError("@axe-core/playwright is not installed: run frontend_install")
    steps = []
    if install_browser:
        res = await runner.run(["npx", "playwright", "install", "chromium"], cwd=fdir, timeout=1800)
        steps.append({"step": "playwright install chromium", **be._brief(res)})
        if not res.ok:
            return {"ok": False, "steps": steps}
    report_file = fdir / "test-results" / "ux-audit.json"
    report_file.unlink(missing_ok=True)
    res = await runner.run(["npx", "playwright", "test", "e2e/screens.spec.ts"], cwd=fdir, timeout=1200)
    screens = json.loads(report_file.read_text(encoding="utf-8"))["screens"] if report_file.is_file() else []
    for item in screens:
        item["blocking"] = [v for v in item["violations"] if v.get("impact") in ("serious", "critical")]
    out: dict[str, Any] = {
        "ok": res.ok,
        "steps": steps,
        "screens": screens,
        "audited": len(screens),
        "blocking": sum(len(i["blocking"]) for i in screens),
        "screenshots": workspace.relative(workspace.project_path(project.slug, "docs/ux/screenshots")),
        **be._brief(res),
    }
    text = res.stdout + res.stderr
    if "Executable doesn't exist" in text or "playwright install" in text:
        out["hint"] = "Playwright's browser is missing: run ux_audit with install_browser=true"
    elif "no such table" in text:
        out["hint"] = "the database has no tables: create a migration first (db_migration_create)"
    elif not screens and not res.ok:
        out["hint"] = "no screen was audited; see output_tail"
    return out


def run(
    workspace: Workspace, procs: ProcessManager, project: Project, *, port: int, backend_url: str | None
) -> dict[str, Any]:
    _require_modules(workspace, project)
    if not 1024 <= port <= 65535:
        raise SDLCError("port must be between 1024 and 65535")
    url = f"http://127.0.0.1:{port}"
    env = {"BACKEND_URL": backend_url} if backend_url else None
    proc = procs.start(
        f"{project.slug}:frontend",
        pack(project).dev_command(port),
        cwd=frontend_dir(workspace, project),
        env=env,
        url=url,
    )
    healthy = procs.wait_http(proc, url, timeout=60)
    info = proc.info()
    info["healthy"] = healthy
    if not healthy:
        info["log_tail"] = procs.tail(proc.id, 40)
    return info
