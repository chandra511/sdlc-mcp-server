"""Project toolset: projects, status dashboard, lifecycle phase gates."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from sdlc_forge.services import flow, gates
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

    @ts.tool("project", title="Tools allowed in the current phase", read_only=True, idempotent=True)
    def phase_tools(project: str) -> dict[str, Any]:
        """Which tools that change this project can run in its current phase, by toolset, and the phase in
        which each other one unlocks. Tools can't run ahead of the project's phase (going back is fine);
        read-only tools always run. Advance with lifecycle_gates and lifecycle_advance."""
        import inspect

        from sdlc_forge.services import gate_evidence, phase_guard

        with app.db.session() as s:
            p = get_project(s, project)
            phase, enforced = p.phase, bool(gate_evidence.project_policy(p)["require_phase_order"])
        tools = [
            (spec.name, t.name, bool(spec.annotations and spec.annotations.read_only_hint))
            for t in ts.toolsets.values()
            if t.name in ts.enabled
            for spec in t.tools
            if "project" in inspect.signature(spec.fn).parameters
        ]
        out = phase_guard.allowed_now(tools, phase, app.settings.policy.protected_envs)
        out["enforced"] = enforced and app.settings.policy.enforce_phase_order
        if not out["enforced"]:
            out["notes"].append("phase order is not enforced for this project; every tool runs")
        return out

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

    @ts.tool("project", title="Start the delivery flow")
    def flow_start(project: str, owners: dict[str, str] | None = None) -> dict[str, Any]:
        """Run the project team by team: analysis (product owner signs off), architecture (tech lead), ux
        (design lead), backend (tech lead), frontend (design lead), qa (QA lead), devops (DevOps lead) and
        release (product owner). owners maps a stage to the person who owns it, e.g. {"ux": "Priya"}. Once
        started, leaving a lifecycle phase needs the sign-off of every stage working in it. Call again to
        change owners."""
        with app.db.session() as s:
            return flow.start(s, get_project(s, project), owners or {})

    @ts.tool("project", title="Delivery status board", read_only=True)
    def flow_status(project: str, write_file: bool = True) -> dict[str, Any]:
        """Every team stage with its owner, exit checks (passing or not, with the evidence and the tool to
        use next), state (not_started, in_progress, ready_for_signoff, signed_off, reopened when a check fails
        after sign-off) and sign-off; what blocks the current phase and the next actions. write_file writes
        docs/delivery/status.md."""
        with app.db.session() as s:
            p = get_project(s, project)
            return flow.board(s, app.workspace, p) if write_file else flow.status(s, p)

    @ts.tool("project", title="Record a stage sign-off")
    def flow_signoff(
        project: str,
        stage: Literal["analysis", "architecture", "ux", "backend", "frontend", "qa", "devops", "release"],
        approver: str,
        note: str = "",
        confirm_token: str | None = None,
    ) -> dict[str, Any]:
        """Record that a named person (the stage's approver role) signed off a stage whose checks all pass.
        Only for a sign-off the user gave you; the first call returns a summary and a confirm_token, and the
        sign-off is recorded when called again with the token after the user approves."""
        with app.db.session() as s:
            p = get_project(s, project)
            failing = [c["check"] for c in flow.check_stage(s, p, flow.BY_ID[stage]) if not c["passed"]]
            if failing:
                return {"signed_off": False, "failing": failing, "board": flow.status(s, p)["next_actions"]}
            gate = app.confirm_gate(
                "flow_signoff",
                {"project": p.slug, "stage": stage, "approver": approver, "note": note},
                f"Record that {approver} ({flow.BY_ID[stage].approver}) signed off the {stage} stage "
                f"of {p.name}.",
                confirm_token,
            )
            if gate is not None:
                return gate
            return {"signed_off": True, **flow.signoff(s, p, stage, approver, note)}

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
        """Technology stacks a project can be created with (docs/stack-packs.md: what each generates)."""
        return {"default": svc.DEFAULT_PRESET, "presets": svc.STACK_PRESETS}
