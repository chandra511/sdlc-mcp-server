"""MCP resources (always available, independent of toolsets)."""

from __future__ import annotations

import json
from importlib import resources as pkg_resources
from typing import TYPE_CHECKING

from sdlc_forge.core.errors import SDLCError

if TYPE_CHECKING:
    from sdlc_forge.app import App

STANDARDS_PACKAGE = "sdlc_forge.standards"


def _standard_topics() -> list[str]:
    root = pkg_resources.files(STANDARDS_PACKAGE)
    return sorted(p.name.removesuffix(".md") for p in root.iterdir() if p.name.endswith(".md"))


def register(app: App) -> None:
    server = app.server

    @server.resource("sdlc://server/info", name="server_info", mime_type="application/json")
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

    @server.resource("sdlc://standards", name="standards_index", mime_type="application/json")
    def standards_index() -> str:
        """Topics available under sdlc://standards/{topic}."""
        return json.dumps({"topics": _standard_topics()})

    @server.resource("sdlc://standards/{topic}", name="standard", mime_type="text/markdown")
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

    @server.resource("sdlc://projects", name="projects", mime_type="application/json")
    def projects_index() -> str:
        """All active projects and their lifecycle phase."""
        with app.db.session() as s:
            return _json(projects.list_projects(s, include_archived=False))

    @server.resource("sdlc://projects/{slug}/status", name="project_status", mime_type="application/json")
    def project_status(slug: str) -> str:
        """Lifecycle dashboard for one project."""
        with app.db.session() as s:
            return _json(projects.status(s, slug))

    @server.resource(
        "sdlc://projects/{slug}/requirements", name="project_requirements", mime_type="application/json"
    )
    def project_requirements(slug: str) -> str:
        """All requirements of a project."""
        with app.db.session() as s:
            p = get_project(s, slug, allow_archived=True)
            return _json(
                requirements.list_requirements(s, p, type_=None, priority=None, status=None, search=None)
            )

    @server.resource("sdlc://projects/{slug}/backlog", name="project_backlog", mime_type="application/json")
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

    @server.resource("sdlc://projects/{slug}/sprints", name="project_sprints", mime_type="application/json")
    def project_sprints(slug: str) -> str:
        """Sprints with committed and done points."""
        with app.db.session() as s:
            return _json(planning.list_sprints(s, get_project(s, slug, allow_archived=True)))

    @server.resource(
        "sdlc://projects/{slug}/traceability", name="project_traceability", mime_type="application/json"
    )
    def project_traceability(slug: str) -> str:
        """Requirement -> story -> task traceability with gaps."""
        with app.db.session() as s:
            return _json(requirements.traceability(s, get_project(s, slug, allow_archived=True)))

    @server.resource("sdlc://projects/{slug}/gates", name="project_gates", mime_type="application/json")
    def project_gates(slug: str) -> str:
        """Phase gate rules, with an evaluation of the project's next gate."""
        with app.db.session() as s:
            p = get_project(s, slug, allow_archived=True)
            idx = projects.PHASES.index(p.phase)
            nxt = gates.evaluate(s, p, projects.PHASES[idx + 1]) if idx + 1 < len(projects.PHASES) else None
            return _json({"phase": p.phase, "gates": gates.describe(p), "next_gate": nxt})

    @server.resource("sdlc://projects/{slug}/prd", name="project_prd", mime_type="text/markdown")
    def project_prd(slug: str) -> str:
        """The PRD rendered from current project data (not written to disk)."""
        with app.db.session() as s:
            return exports.render_doc(s, get_project(s, slug, allow_archived=True), "prd")[1]

    # ---- design ----------------------------------------------------------------
    @server.resource(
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

    @server.resource("sdlc://projects/{slug}/adr/{number}", name="project_adr", mime_type="application/json")
    def project_adr(slug: str, number: str) -> str:
        """One architecture decision record."""
        with app.db.session() as s:
            p = get_project(s, slug, allow_archived=True)
            match = [a for a in architecture.list_adrs(s, p, None) if str(a["number"]) == number.lstrip("0")]
            if not match:
                raise SDLCError(f"ADR {number} not found")
            return _json(match[0])

    @server.resource("sdlc://projects/{slug}/openapi", name="project_openapi", mime_type="application/json")
    def project_openapi(slug: str) -> str:
        """The OpenAPI 3.1 document built from the API design."""
        with app.db.session() as s:
            return _json(api.build_openapi(s, get_project(s, slug, allow_archived=True)))

    @server.resource("sdlc://projects/{slug}/erd", name="project_erd", mime_type="text/plain")
    def project_erd(slug: str) -> str:
        """Mermaid ER diagram of the data model."""
        with app.db.session() as s:
            return datamodel.er_diagram(s, get_project(s, slug, allow_archived=True))

    @server.resource("sdlc://projects/{slug}/threats", name="project_threats", mime_type="application/json")
    def project_threats(slug: str) -> str:
        """The STRIDE threat model."""
        with app.db.session() as s:
            p = get_project(s, slug, allow_archived=True)
            return _json(threat_service.list_threats(s, p, status=None, category=None, min_score=0))
