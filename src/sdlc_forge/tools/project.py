"""Project toolset: projects, status dashboard, lifecycle phase gates."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sdlc_forge.services import gates
from sdlc_forge.services import projects as svc
from sdlc_forge.services.common import Methodology, Phase, get_project

if TYPE_CHECKING:
    from sdlc_forge.app import App


def register(app: App) -> None:
    ts = app.toolsets

    @ts.tool("project", title="Create a project")
    async def project_create(
        name: str,
        description: str = "",
        vision: str = "",
        methodology: Methodology = "scrum",
        stack_preset: str = svc.DEFAULT_PRESET,
        slug: str | None = None,
        init_git: bool = True,
    ) -> dict[str, Any]:
        """Create a new project: a workspace folder with sdlc.yaml, README, CHANGELOG, .gitignore and docs/,
        a git repository on branch main, default environments (dev, staging, prod; prod is protected), and
        lifecycle phase 'inception'. `vision` is the product vision statement the first gate checks."""
        with app.db.session() as s:
            return await svc.create_project(
                s,
                app.workspace,
                app.runner,
                name=name,
                description=description,
                vision=vision,
                methodology=methodology,
                stack_preset=stack_preset,
                slug=slug,
                init_git=init_git,
            )

    @ts.tool("project", title="List projects", read_only=True, idempotent=True)
    def project_list(include_archived: bool = False) -> list[dict[str, Any]]:
        """All projects with their lifecycle phase."""
        with app.db.session() as s:
            return svc.list_projects(s, include_archived)

    @ts.tool("project", title="Get a project", read_only=True, idempotent=True)
    def project_get(project: str) -> dict[str, Any]:
        """Full project record including stack and environments. `project` is the slug."""
        with app.db.session() as s:
            return svc.project_summary(get_project(s, project, allow_archived=True))

    @ts.tool("project", title="Update a project", idempotent=True)
    def project_update(
        project: str,
        name: str | None = None,
        description: str | None = None,
        vision: str | None = None,
        methodology: Methodology | None = None,
    ) -> dict[str, Any]:
        """Change a project's name, description, vision or methodology. Phase changes go through
        lifecycle_advance."""
        with app.db.session() as s:
            p = get_project(s, project)
            for field, value in (
                ("name", name),
                ("description", description),
                ("vision", vision),
                ("methodology", methodology),
            ):
                if value is not None:
                    setattr(p, field, value.strip() if isinstance(value, str) else value)
            s.flush()
            return svc.project_summary(p)

    @ts.tool("project", title="Archive or unarchive a project", idempotent=True)
    def project_archive(project: str, archived: bool = True) -> dict[str, Any]:
        """Archive a project (hidden from lists, read-only for most tools) or unarchive it. Files and data are
        kept, so this is reversible."""
        with app.db.session() as s:
            p = get_project(s, project, allow_archived=True)
            p.archived = archived
            return {"project": p.slug, "archived": p.archived}

    @ts.tool("project", title="Project status dashboard", read_only=True, idempotent=True)
    def project_status(project: str) -> dict[str, Any]:
        """Dashboard: current phase, readiness for the next phase gate (with failing rules), counts of
        requirements/stories/tasks, active sprint progress, high risks, blocked tasks, last gate decision."""
        with app.db.session() as s:
            return svc.status(s, project)

    @ts.tool("project", title="Show phase gates", read_only=True, idempotent=True)
    def lifecycle_gates(project: str | None = None, evaluate_next: bool = True) -> dict[str, Any]:
        """The exit criteria for every lifecycle transition. With a project, also evaluates the gate for its
        next phase so you can see what is still missing."""
        with app.db.session() as s:
            p = get_project(s, project, allow_archived=True) if project else None
            out: dict[str, Any] = {"phases": list(svc.PHASES), "gates": gates.describe(p)}
            if p is not None:
                out["current_phase"] = p.phase
                idx = svc.PHASES.index(p.phase)
                if evaluate_next and idx + 1 < len(svc.PHASES):
                    out["next_gate"] = gates.evaluate(s, p, svc.PHASES[idx + 1])
            return out

    @ts.tool("project", title="Advance the lifecycle phase")
    def lifecycle_advance(
        project: str, to_phase: Phase, override_reason: str | None = None
    ) -> dict[str, Any]:
        """Move a project to the next lifecycle phase. The phase gate is evaluated and recorded; if any rule
        fails, the project stays where it is and the failing rules are returned. Overriding a failed gate (or
        moving back a phase) needs `override_reason`. Only override when the user has agreed to it."""
        with app.db.session() as s:
            p = get_project(s, project)
            return gates.advance(s, p, to_phase, override_reason)

    @ts.tool("project", title="List stack presets", read_only=True, idempotent=True)
    def stack_presets_list() -> dict[str, Any]:
        """Technology stacks a project can be created with. Code generation for them arrives in Phases 3-4."""
        return {"default": svc.DEFAULT_PRESET, "presets": svc.STACK_PRESETS}
