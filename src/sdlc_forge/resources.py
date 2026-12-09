"""MCP resources (always available, independent of toolsets)."""

from __future__ import annotations

import functools
import json
import re
from collections.abc import Callable
from importlib import resources as pkg_resources
from typing import TYPE_CHECKING, Any

from mcp.server.mcpserver.exceptions import ResourceError

from sdlc_forge.core.errors import SDLCError

if TYPE_CHECKING:
    from sdlc_forge.app import App

STANDARDS_PACKAGE = "sdlc_forge.standards"
PLAYBOOKS_PACKAGE = "sdlc_forge.playbooks"


def _standard_topics() -> list[str]:
    root = pkg_resources.files(STANDARDS_PACKAGE)
    return sorted(p.name.removesuffix(".md") for p in root.iterdir() if p.name.endswith(".md"))


def register(app: App) -> None:
    server = app.server

    def resource(uri: str, **kwargs: Any) -> Callable[[Callable[..., str]], Any]:
        """``server.resource`` that reports SDLC errors (unknown project, release...) with their message
        instead of the SDK's generic "Error creating resource"."""

        def decorator(fn: Callable[..., str]) -> Any:
            @functools.wraps(fn)
            def wrapped(*args: Any, **kw: Any) -> str:
                try:
                    return fn(*args, **kw)
                except SDLCError as exc:
                    raise ResourceError(str(exc)) from exc

            return server.resource(uri, **kwargs)(wrapped)

        return decorator

    @resource("sdlc://server/info", name="server_info", mime_type="application/json")
    def server_info() -> str:
        """Server version, workspace and enabled toolsets."""
        return json.dumps(
            {
                "workspace_root": str(app.workspace.root),
                "toolsets": app.toolsets.describe(),
                "database_revision": app.db.current_revision(),
            },
            indent=2,
        )

    @resource("sdlc://standards", name="standards_index", mime_type="application/json")
    def standards_index() -> str:
        """Topics available under sdlc://standards/{topic}."""
        return json.dumps({"topics": _standard_topics()})

    @resource("sdlc://standards/{topic}", name="standard", mime_type="text/markdown")
    def standard(topic: str) -> str:
        """Company engineering standards: git workflow, definition of done, severity matrix, etc."""
        if topic not in _standard_topics():
            raise SDLCError(f"unknown standard {topic!r}; available: {', '.join(_standard_topics())}")
        return pkg_resources.files(STANDARDS_PACKAGE).joinpath(f"{topic}.md").read_text(encoding="utf-8")

    # ---- project state -----------------------------------------------------
    from sdlc_forge.services import (
        api,
        architecture,
        datamodel,
        exports,
        gates,
        planning,
        projects,
        requirements,
    )
    from sdlc_forge.services import threats as threat_service
    from sdlc_forge.services.common import get_project

    def _json(value: object) -> str:
        return json.dumps(value, indent=2, default=str)

    @resource("sdlc://projects", name="projects", mime_type="application/json")
    def projects_index() -> str:
        """All active projects and their lifecycle phase."""
        with app.db.session() as s:
            return _json(projects.list_projects(s, include_archived=False))

    @resource("sdlc://projects/{slug}/status", name="project_status", mime_type="application/json")
    def project_status(slug: str) -> str:
        """Lifecycle dashboard for one project."""
        with app.db.session() as s:
            return _json(projects.status(s, slug))

    @resource(
        "sdlc://projects/{slug}/requirements", name="project_requirements", mime_type="application/json"
    )
    def project_requirements(slug: str) -> str:
        """All requirements of a project."""
        with app.db.session() as s:
            p = get_project(s, slug, allow_archived=True)
            return _json(
                requirements.list_requirements(s, p, type_=None, priority=None, status=None, search=None)
            )

    @resource("sdlc://projects/{slug}/backlog", name="project_backlog", mime_type="application/json")
    def project_backlog(slug: str) -> str:
        """Epics, all stories, and the stories not yet planned into a sprint."""
        with app.db.session() as s:
            p = get_project(s, slug, allow_archived=True)
            stories = planning.list_stories(s, p, status=None, epic=None, sprint=None, unplanned_only=False)
            return _json(
                {
                    "epics": planning.list_epics(s, p),
                    "stories": stories,
                    "unplanned": [
                        st["key"] for st in stories if st["sprint"] is None and st["status"] != "done"
                    ],
                }
            )

    @resource("sdlc://projects/{slug}/sprints", name="project_sprints", mime_type="application/json")
    def project_sprints(slug: str) -> str:
        """Sprints with committed and done points."""
        with app.db.session() as s:
            return _json(planning.list_sprints(s, get_project(s, slug, allow_archived=True)))

    @resource(
        "sdlc://projects/{slug}/traceability", name="project_traceability", mime_type="application/json"
    )
    def project_traceability(slug: str) -> str:
        """Requirement -> story -> task traceability with gaps."""
        with app.db.session() as s:
            return _json(requirements.traceability(s, get_project(s, slug, allow_archived=True)))

    @resource("sdlc://projects/{slug}/gates", name="project_gates", mime_type="application/json")
    def project_gates(slug: str) -> str:
        """Phase gate rules, with an evaluation of the project's next gate."""
        with app.db.session() as s:
            p = get_project(s, slug, allow_archived=True)
            idx = projects.PHASES.index(p.phase)
            nxt = gates.evaluate(s, p, projects.PHASES[idx + 1]) if idx + 1 < len(projects.PHASES) else None
            return _json({"phase": p.phase, "gates": gates.describe(p), "next_gate": nxt})

    @resource("sdlc://projects/{slug}/prd", name="project_prd", mime_type="text/markdown")
    def project_prd(slug: str) -> str:
        """The PRD rendered from current project data (not written to disk)."""
        with app.db.session() as s:
            return exports.render_doc(s, get_project(s, slug, allow_archived=True), "prd")[1]

    # ---- design ----------------------------------------------------------------
    @resource(
        "sdlc://projects/{slug}/architecture", name="project_architecture", mime_type="application/json"
    )
    def project_architecture(slug: str) -> str:
        """Components, ADRs and NFR design measures."""
        with app.db.session() as s:
            p = get_project(s, slug, allow_archived=True)
            return _json(
                {
                    "components": architecture.list_components(s, p),
                    "adrs": architecture.list_adrs(s, p, None),
                    "nfr": architecture.nfr_checklist(s, p),
                }
            )

    @resource("sdlc://projects/{slug}/adr/{number}", name="project_adr", mime_type="application/json")
    def project_adr(slug: str, number: str) -> str:
        """One architecture decision record."""
        with app.db.session() as s:
            p = get_project(s, slug, allow_archived=True)
            match = [a for a in architecture.list_adrs(s, p, None) if str(a["number"]) == number.lstrip("0")]
            if not match:
                raise SDLCError(f"ADR {number} not found")
            return _json(match[0])

    @resource("sdlc://projects/{slug}/openapi", name="project_openapi", mime_type="application/json")
    def project_openapi(slug: str) -> str:
        """The OpenAPI 3.1 document built from the API design."""
        with app.db.session() as s:
            return _json(api.build_openapi(s, get_project(s, slug, allow_archived=True)))

    @resource("sdlc://projects/{slug}/erd", name="project_erd", mime_type="text/plain")
    def project_erd(slug: str) -> str:
        """Mermaid ER diagram of the data model."""
        with app.db.session() as s:
            return datamodel.er_diagram(s, get_project(s, slug, allow_archived=True))

    @resource("sdlc://projects/{slug}/threats", name="project_threats", mime_type="application/json")
    def project_threats(slug: str) -> str:
        """The STRIDE threat model."""
        with app.db.session() as s:
            p = get_project(s, slug, allow_archived=True)
            return _json(threat_service.list_threats(s, p, status=None, category=None, min_score=0))

    # ---- quality, environments, releases -----------------------------------------------------------
    from sdlc_forge.services import deploy as deploy_service
    from sdlc_forge.services import environments as env_service
    from sdlc_forge.services import findings as finding_service
    from sdlc_forge.services import release as release_service
    from sdlc_forge.services import testing as testing_service

    @resource(
        "sdlc://projects/{slug}/tests/latest", name="project_tests_latest", mime_type="application/json"
    )
    def project_tests_latest(slug: str) -> str:
        """The latest test run of each kind (unit, api, e2e, perf...), with trends and flaky candidates."""
        with app.db.session() as s:
            p = get_project(s, slug, allow_archived=True)
            return _json(testing_service.report(s, p, kind=None, last=20))

    @resource(
        "sdlc://projects/{slug}/security/findings", name="project_findings", mime_type="application/json"
    )
    def project_findings(slug: str) -> str:
        """Security and quality findings from the scanners, most severe first, with triage status."""
        with app.db.session() as s:
            p = get_project(s, slug, allow_archived=True)
            return _json(
                finding_service.list_findings(
                    s,
                    p,
                    category=None,
                    scan_category=None,
                    status=None,
                    min_severity=None,
                    tool=None,
                    limit=200,
                )
            )

    @resource(
        "sdlc://projects/{slug}/environments/{env}", name="project_environment", mime_type="application/json"
    )
    def project_environment(slug: str, env: str) -> str:
        """An environment's configuration (secret names and fingerprints only, never values) and its recent
        deployments. For live health call the `env_health` tool."""
        with app.db.session() as s:
            p = get_project(s, slug, allow_archived=True)
            data = env_service.env_dict(s, env_service.get_env(s, p, env))
            data["deployments"] = deploy_service.history(s, p, env, 10)
            return _json(data)

    @resource(
        "sdlc://projects/{slug}/releases/{version}", name="project_release", mime_type="application/json"
    )
    def project_release(slug: str, version: str) -> str:
        """A release record: status, approval, artifacts, gate evidence, changelog and notes."""
        with app.db.session() as s:
            p = get_project(s, slug, allow_archived=True)
            match = [r for r in release_service.list_releases(s, p) if r["version"] == version.lstrip("v")]
            if not match:
                raise SDLCError(f"no release {version} in {slug}")
            data = match[0]
            notes = app.workspace.resolve(data["notes_path"]) if data.get("notes_path") else None
            data["notes"] = notes.read_text(encoding="utf-8")[:20000] if notes and notes.is_file() else None
            return _json(data)

    # ---- templates and playbooks -------------------------------------------------------------------
    from sdlc_forge.services import packs
    from sdlc_forge.services.packs.frontend_base import template_files

    def _template_dirs() -> list[str]:
        root = pkg_resources.files("sdlc_forge").joinpath("templates")
        return sorted(p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith("_"))

    @resource("sdlc://templates", name="templates", mime_type="application/json")
    def templates_index() -> str:
        """The stack packs (backend and frontend frameworks), their template directories, and the presets."""
        from sdlc_forge.services.projects import STACK_PRESETS

        return _json(
            {
                "backend_packs": [p.describe() for p in packs.BACKEND_PACKS.values()],
                "frontend_packs": [
                    {**p.describe(), "templates": list(p.template_dirs)}
                    for p in packs.FRONTEND_PACKS.values()
                ],
                "template_dirs": _template_dirs(),
                "presets": STACK_PRESETS,
                "detail": "sdlc://templates/{pack} lists the files and variables of one template directory",
            }
        )

    @resource("sdlc://templates/{pack}", name="template_pack", mime_type="application/json")
    def template_pack(pack: str) -> str:
        """The files of one template directory and the template variables they use."""
        if pack not in _template_dirs():
            raise SDLCError(f"unknown template pack {pack!r}; available: {', '.join(_template_dirs())}")
        files = template_files(pack)
        names = re.compile(r"{{-?\s*([A-Za-z_]\w*)|{%-?\s*if\s+(?:not\s+)?([A-Za-z_]\w*)")
        variables = sorted({a or b for _, text in files for a, b in names.findall(text)})
        return _json({"pack": pack, "files": [rel for rel, _ in files], "variables": variables})

    def _playbooks() -> list[str]:
        root = pkg_resources.files(PLAYBOOKS_PACKAGE)
        return sorted(p.name.removesuffix(".md") for p in root.iterdir() if p.name.endswith(".md"))

    @resource("sdlc://playbooks", name="playbooks_index", mime_type="application/json")
    def playbooks_index() -> str:
        """Names available under sdlc://playbooks/{name}."""
        return json.dumps({"playbooks": _playbooks()})

    @resource("sdlc://playbooks/{name}", name="playbook", mime_type="text/markdown")
    def playbook(name: str) -> str:
        """Step-by-step playbooks: new project, new feature, hotfix, incident, release."""
        if name not in _playbooks():
            raise SDLCError(f"unknown playbook {name!r}; available: {', '.join(_playbooks())}")
        return pkg_resources.files(PLAYBOOKS_PACKAGE).joinpath(f"{name}.md").read_text(encoding="utf-8")
