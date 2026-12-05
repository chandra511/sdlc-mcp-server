"""React + Vite frontend: scaffold, generate the API client and entity metadata, install, build, test, run,
end-to-end tests."""

from __future__ import annotations

import json
import re
from importlib import resources as pkg_resources
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.core.codegen import CodeWriter, GenFile
from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.processes import ProcessManager
from sdlc_forge.core.runner import Runner
from sdlc_forge.core.templates import render
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import ApiEndpoint, DataEntity, Project
from sdlc_forge.services import api
from sdlc_forge.services import backend as be
from sdlc_forge.services import codegen_ts as ts

PACK = "frontend-react-vite"
FRONTEND = "frontend"
RENAMES = {"gitignore": ".gitignore", "env.example": ".env.example", "dockerignore": ".dockerignore"}
ONCE = {"src/customRoutes.tsx"}
PORTS = {"backend": 8000, "frontend": 5173, "e2e_backend": 8011, "e2e_frontend": 5183}


def state(project: Project) -> dict[str, Any]:
    return dict((project.stack or {}).get("frontend") or {})


def set_state(project: Project, **changes: Any) -> None:
    stack = dict(project.stack or {})
    fe = dict(stack.get("frontend") or {})
    fe.update(changes)
    stack["frontend"] = fe
    project.stack = stack


def frontend_dir(workspace: Workspace, project: Project) -> Path:
    return workspace.project_path(project.slug, FRONTEND)


def _require(project: Project) -> None:
    if not state(project).get("scaffolded"):
        raise SDLCError("the frontend is not scaffolded yet; run frontend_scaffold first")


def _pack_files() -> list[tuple[str, str]]:
    """(relative path inside the pack, text) for every file in the template pack."""
    root = pkg_resources.files("sdlc_forge").joinpath("templates", PACK)
    out: list[tuple[str, str]] = []

    def walk(node: Any, prefix: str) -> None:
        for child in sorted(node.iterdir(), key=lambda c: c.name):
            rel = f"{prefix}{child.name}"
            if child.is_dir():
                walk(child, rel + "/")
            else:
                out.append((rel, child.read_text(encoding="utf-8")))

    walk(root, "")
    return out


def _js_args(args: list[str]) -> str:
    """A JS array literal of process arguments; "{port}" placeholders refer to the script's `port`."""
    out = []
    for arg in args:
        if arg == "{port}":
            out.append("port")
        elif "{port}" in arg:
            out.append("`" + arg.replace("{port}", "${port}") + "`")
        else:
            out.append(json.dumps(arg))
    return "[" + ", ".join(out) + "]"


def _context(project: Project) -> dict[str, Any]:
    e2e = be.pack(project).e2e_commands()
    return {
        "e2e_migrate": _js_args(e2e["migrate"]),
        "e2e_seed": _js_args(e2e["seed"]),
        "e2e_serve": _js_args(e2e["serve"]),
        "e2e_runtime": be.pack(project).e2e_runtime_js(),
        "name": project.name,
        "slug": project.slug,
        "version": project.version,
        "backend_port": PORTS["backend"],
        "frontend_port": PORTS["frontend"],
        "e2e_backend_port": PORTS["e2e_backend"],
        "e2e_frontend_port": PORTS["e2e_frontend"],
    }


def _static(project: Project) -> list[GenFile]:
    ctx = _context(project)
    files = []
    for rel, text in _pack_files():
        out = rel
        if rel.endswith(".j2"):
            out = rel[:-3]
            text = render(f"{PACK}/{rel}", **ctx)
        parts = out.split("/")
        parts[-1] = RENAMES.get(parts[-1], parts[-1])
        out = "/".join(parts)
        files.append(GenFile(f"{FRONTEND}/{out}", text, "once" if out in ONCE else "owned"))
    return files


def _generated(s: Session, project: Project) -> tuple[list[GenFile], dict[str, Any]]:
    entities = list(
        s.scalars(select(DataEntity).where(DataEntity.project_id == project.id).order_by(DataEntity.name))
    )
    endpoints = list(s.scalars(select(ApiEndpoint).where(ApiEndpoint.project_id == project.id)))
    bstate = be.backend_state(project)
    auth = bstate.get("auth") == "jwt"
    user = next((e for e in entities if e.name == "User"), None)
    role = next((f for f in user.fields if f["name"] == "role"), None) if user else None
    default_role = None
    if role:
        default_role = role.get("default") or (role.get("enum_values") or [None])[0]
    spec = api.build_openapi(s, project)
    types = ts.build_types(spec)
    endpoints_ts, names = ts.build_endpoints(spec)
    meta = ts.build_meta(entities, endpoints, auth, default_role)
    config = ts.build_app_config(project.name, auth, default_role, user)
    files = [
        GenFile(f"{FRONTEND}/src/api/types.ts", types),
        GenFile(f"{FRONTEND}/src/api/endpoints.ts", endpoints_ts),
        GenFile(f"{FRONTEND}/src/api/auth.ts", ts.build_auth_ts(auth, names)),
        GenFile(f"{FRONTEND}/src/entities.meta.json", json.dumps(meta, indent=2) + "\n"),
        GenFile(f"{FRONTEND}/src/entities.ts", ts.build_entities_ts(meta)),
        GenFile(f"{FRONTEND}/src/app.config.json", json.dumps(config, indent=2) + "\n"),
    ]
    summary = {
        "operations": len(names),
        "entities": [
            {"name": e["name"], "route": e["route"], "ops": sorted(e["ops"])} for e in meta["entities"]
        ],
        "auth": auth,
        "default_role": default_role,
    }
    return files, summary


def scaffold(
    s: Session, workspace: Workspace, project: Project, *, dry_run: bool, force: bool
) -> dict[str, Any]:
    if not be.backend_state(project).get("scaffolded"):
        raise SDLCError("scaffold the backend first (backend_scaffold): the frontend is built on its API")
    gen, summary = _generated(s, project)
    report = CodeWriter(workspace, project.slug).write(_static(project) + gen, dry_run=dry_run, force=force)
    if not dry_run:
        set_state(project, scaffolded=True, framework="react-vite")
    return {
        "files": report.as_dict(include_diffs=dry_run),
        "generated": summary,
        "next_steps": ["frontend_install", "frontend_test", "frontend_build", "frontend_run"],
    }


def generate(
    s: Session, workspace: Workspace, project: Project, *, dry_run: bool, force: bool
) -> dict[str, Any]:
    _require(project)
    gen, summary = _generated(s, project)
    report = CodeWriter(workspace, project.slug).write(_static(project) + gen, dry_run=dry_run, force=force)
    return {**report.as_dict(include_diffs=dry_run), "generated": summary}


_PAGE_NAME = re.compile(r"^[A-Z][A-Za-z0-9]{1,40}$")
_ROUTE = re.compile(r"^/[a-z0-9/-]*$")


def add_page(
    workspace: Workspace, project: Project, *, name: str, route: str, title: str, auth_required: bool
) -> dict[str, Any]:
    _require(project)
    if not _PAGE_NAME.match(name):
        raise SDLCError("name must be PascalCase, e.g. 'Reports'")
    if not _ROUTE.match(route):
        raise SDLCError("route must look like /reports or /reports/monthly")
    page = workspace.project_path(project.slug, f"{FRONTEND}/src/pages/custom/{name}Page.tsx")
    if page.exists():
        raise SDLCError(f"{workspace.relative(page)} already exists")
    workspace.write_text(
        page,
        (
            f"// Created by SDLC Forge (frontend_add_page). This page is yours to edit.\n"
            f"export default function {name}Page() {{\n"
            "  return (\n"
            "    <section>\n"
            f"      <h1>{title}</h1>\n"
            '      <p className="muted">Build this page here.</p>\n'
            "    </section>\n"
            "  );\n"
            "}\n"
        ),
    )
    routes = workspace.project_path(project.slug, f"{FRONTEND}/src/customRoutes.tsx")
    text = routes.read_text(encoding="utf-8")
    marker = "  // sdlc-forge:custom-routes"
    if marker not in text:
        raise SDLCError(
            "src/customRoutes.tsx no longer has the '// sdlc-forge:custom-routes' marker; "
            "add the route by hand"
        )
    imp = f'import {name}Page from "./pages/custom/{name}Page";\n'
    text = text.replace(
        'import type { ReactElement } from "react";\n',
        'import type { ReactElement } from "react";\n\n' + imp,
        1,
    )
    auth = "true" if auth_required else "false"
    entry = f"  {{ path: {json.dumps(route)}, element: <{name}Page />, auth: {auth} }},\n"
    text = text.replace(marker, entry + marker, 1)
    workspace.write_text(routes, text)
    return {"page": workspace.relative(page), "route": route, "registered_in": workspace.relative(routes)}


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
    dist = frontend_dir(workspace, project) / "dist"
    if res.ok and dist.is_dir():
        files = [p for p in dist.rglob("*") if p.is_file()]
        out["dist"] = {"files": len(files), "bytes": sum(p.stat().st_size for p in files)}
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
    res = await runner.run(["npx", "playwright", "test"], cwd=frontend_dir(workspace, project), timeout=1200)
    out: dict[str, Any] = {"ok": res.ok, "steps": steps, **be._brief(res)}
    junit = frontend_dir(workspace, project) / "test-results" / "e2e-junit.xml"
    if junit.is_file():
        out["results"] = be.parse_junit(junit)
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
        ["npm", "run", "dev", "--", "--port", str(port), "--strictPort", "--host", "127.0.0.1"],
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
