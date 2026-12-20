"""Delivery flow: the project moves through team stages like a software company does (analysis, architecture,
UX, backend, frontend, QA, DevOps, release). Each stage has an owner, exit checks built from the evidence the
other tools record, and a sign-off by a named person. Once the flow is started, leaving a lifecycle phase also
needs the sign-off of every stage that works in it. The status board shows where every stage stands and what
to do next."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import DeliveryFlow, Project, Requirement, StageSignoff, UserStory
from sdlc_forge.services import findings as fnd
from sdlc_forge.services.common import PHASES


@dataclass(frozen=True)
class Stage:
    id: str
    team: str
    phase: str
    approver: str
    checks: tuple[str, ...]
    goal: str


STAGES: tuple[Stage, ...] = (
    Stage(
        "analysis",
        "Business analysts",
        "requirements",
        "product owner",
        (
            "vision-defined",
            "stakeholder-identified",
            "functional-requirements",
            "must-have-acceptance-criteria",
            "must-approved",
            "nfr-coverage",
            "requirements-valid",
            "must-stories-written",
        ),
        "Requirements agreed with the client and broken into stories with acceptance criteria",
    ),
    Stage(
        "architecture",
        "Architects",
        "design",
        "tech lead",
        (
            "architecture-defined",
            "adr-accepted",
            "data-model-valid",
            "api-designed",
            "threat-model",
            "nfrs-addressed",
            "stories-designed",
        ),
        "Data model with its rules, API and architecture that serve every must-have story",
    ),
    Stage(
        "ux",
        "UX designers",
        "design",
        "design lead",
        ("ux-designed",),
        "Personas, screens and journeys for every must-have story, with an accessible design system",
    ),
    Stage(
        "backend",
        "Backend developers",
        "implementation",
        "tech lead",
        ("backend-tests-green", "endpoints-implemented", "lint-clean", "typecheck-clean", "coverage"),
        "The API built from the design, its rules enforced and tested",
    ),
    Stage(
        "frontend",
        "Frontend developers",
        "implementation",
        "design lead",
        ("frontend-tests-green", "accessibility-audited"),
        "The screens built from the UX design, tested and passing the accessibility audit",
    ),
    Stage(
        "qa",
        "QA",
        "testing",
        "QA lead",
        ("acceptance-passed", "e2e-green", "no-blocking-defects", "stories-done"),
        "Every acceptance criterion proven by a passing test; no blocking defects",
    ),
    Stage(
        "devops",
        "DevOps",
        "staging",
        "DevOps lead",
        (
            "dependency-audit",
            "sast-clean",
            "secret-scan-clean",
            "migrations-reviewed",
            "staging-healthy",
            "smoke-after-deploy",
        ),
        "Secure build and pipeline; the release candidate healthy on staging",
    ),
    Stage(
        "release",
        "Release management",
        "release",
        "product owner",
        ("uat-approved", "release-documented", "released-and-live", "handover-ready"),
        "Client sign-off, release notes, production release and handover",
    ),
)
BY_ID = {st.id: st for st in STAGES}

HINTS: dict[str, str] = {
    "vision-defined": "project_update(vision=...)",
    "stakeholder-identified": "stakeholder_add",
    "functional-requirements": "requirement_add",
    "must-have-acceptance-criteria": "requirement_update(acceptance_criteria=...)",
    "must-approved": "requirements_approve (after the client agrees)",
    "nfr-coverage": "requirement_add(type='non_functional', category=...)",
    "requirements-valid": "requirement_validate, then fix the findings",
    "must-stories-written": "story_create with requirement_keys and acceptance_criteria",
    "architecture-defined": "component_add",
    "adr-accepted": "adr_create, then adr_update(status='accepted') once agreed",
    "data-model-valid": "data_model_define / data_model_validate",
    "api-designed": "api_crud_design / api_design, api_validate",
    "threat-model": "threat_model_generate, threat_update",
    "nfrs-addressed": "nfr_checklist, nfr_address",
    "stories-designed": "design_apply or api_design / ux_screens_define with stories, traceability_stories",
    "ux-designed": "ux_personas_define, ux_screens_define, ux_review",
    "backend-tests-green": "backend_generate, then test_run(kind='backend')",
    "endpoints-implemented": "write the logic of each stubbed endpoint (see evidence.where), then test_run",
    "lint-clean": "quality_lint, fix the findings",
    "typecheck-clean": "quality_typecheck, fix the findings",
    "coverage": "write tests, test_run(kind='backend')",
    "frontend-tests-green": "frontend_generate, then test_run(kind='frontend')",
    "accessibility-audited": "ux_audit, fix serious and critical findings",
    "acceptance-passed": "acceptance_define for every criterion, acceptance_run",
    "e2e-green": "test_run(kind='e2e')",
    "no-blocking-defects": "defect_list, fix S1/S2 defects",
    "stories-done": "story_update(status='done') for finished stories",
    "dependency-audit": "dependency_audit",
    "sast-clean": "sast_scan",
    "secret-scan-clean": "secret_scan",
    "migrations-reviewed": "db_migration_review",
    "staging-healthy": "deploy(env='staging'), env_health",
    "smoke-after-deploy": "smoke_test(env='staging')",
    "uat-approved": "uat_checklist, release_approve (with the client's name)",
    "release-documented": "release_notes",
    "released-and-live": "release_publish, promote to prod",
    "handover-ready": "handover_package",
    "stages-signed-off": "flow_status, then flow_signoff once each stage's approver agrees",
    "decision-maker": "stakeholder_add(role='client', 'product_owner' or 'sponsor')",
    "accountable-owner": "stakeholder_add(raci='A') for the one accountable stakeholder",
    "sprint-planned": "sprint_create, then sprint_plan",
    "unit-tests-green": "test_run(kind='backend') and test_run(kind='frontend'), fix the failures",
    "api-tests-green": "test_run(kind='backend'), fix the failing API tests",
    "performance-target": "perf_test against staging",
    "dast-clean": "dast_scan, then fix or finding_triage the high-risk issues",
    "no-open-major-incidents": "incident_list, then incident_resolve",
    "monitoring-configured": "observability_setup, observability_up, alert_receiver_add",
    "backups-configured": "backup_schedule",
    "dr-drill-recent": "dr_drill",
}


# ---- checks only the flow uses --------------------------------------------------------------------------


def _must_stories_written(s: Session, p: Project) -> tuple[bool, Any]:
    reqs = s.scalars(
        select(Requirement).where(
            Requirement.project_id == p.id,
            Requirement.priority == "must",
            Requirement.status != "rejected",
        )
    ).all()
    stories = s.scalars(select(UserStory).where(UserStory.project_id == p.id)).all()
    linked = {r.key for st in stories if st.acceptance_criteria for r in st.requirements}
    missing = sorted(r.key for r in reqs if r.type == "functional" and r.key not in linked)
    if not reqs:
        return False, {"detail": "no must-have requirements yet"}
    return not missing, {"without_stories_with_criteria": missing}


def _latest_ok(kind: str, missing: str) -> Any:
    def check(s: Session, p: Project) -> tuple[bool, Any]:
        if kind == "frontend" and not ((p.stack or {}).get("frontend") or {}).get("framework"):
            return True, {"detail": "no frontend: not applicable"}
        run = fnd.latest_test(s, p, kind)
        if run is None:
            return False, {"detail": missing}
        return run.ok, {
            "ok": run.ok,
            "passed": run.passed,
            "failed": run.failed,
            "at": run.created_at.isoformat(),
        }

    return check


EXTRA = {
    "must-stories-written": _must_stories_written,
    "backend-tests-green": _latest_ok("backend", "backend tests never recorded (test_run)"),
    "frontend-tests-green": _latest_ok("frontend", "frontend tests never recorded (test_run)"),
    "accessibility-audited": _latest_ok("a11y", "ux_audit never ran"),
}


def _rules() -> dict[str, Any]:
    from sdlc_forge.services import gates

    found = {r.id: r.check for rules in gates.GATES.values() for r in rules}
    return {**found, **EXTRA}


def check_stage(s: Session, p: Project, stage: Stage) -> list[dict[str, Any]]:
    rules = _rules()
    out = []
    for rid in stage.checks:
        ok, evidence = rules[rid](s, p)
        row: dict[str, Any] = {"check": rid, "passed": bool(ok), "evidence": evidence}
        if not ok:
            row["next"] = HINTS.get(rid, "")
        out.append(row)
    return out


# ---- flow, sign-offs, board ------------------------------------------------------------------------------


def _flow(s: Session, p: Project) -> DeliveryFlow | None:
    return s.scalar(select(DeliveryFlow).where(DeliveryFlow.project_id == p.id))


def start(s: Session, p: Project, owners: dict[str, str]) -> dict[str, Any]:
    unknown = sorted(set(owners) - set(BY_ID))
    if unknown:
        raise SDLCError(f"unknown stages: {', '.join(unknown)} (stages: {', '.join(BY_ID)})")
    row = _flow(s, p)
    if row is None:
        row = DeliveryFlow(project_id=p.id, owners={})
        s.add(row)
    row.owners = {**row.owners, **{k: str(v).strip() for k, v in owners.items() if str(v).strip()}}
    s.flush()
    return status(s, p)


def _signoffs(s: Session, p: Project) -> dict[str, StageSignoff]:
    rows = s.scalars(
        select(StageSignoff)
        .where(StageSignoff.project_id == p.id)
        .order_by(StageSignoff.created_at, StageSignoff.id)
    )
    return {r.stage: r for r in rows}  # the latest per stage


def signoff(s: Session, p: Project, stage_id: str, approver: str, note: str) -> dict[str, Any]:
    stage = BY_ID.get(stage_id)
    if stage is None:
        raise SDLCError(f"unknown stage {stage_id!r} (stages: {', '.join(BY_ID)})")
    if _flow(s, p) is None:
        raise SDLCError("the delivery flow is not started for this project: flow_start")
    approver = approver.strip()
    if len(approver) < 2:
        raise SDLCError("approver must name the person who signed off")
    checks = check_stage(s, p, stage)
    failing = [c["check"] for c in checks if not c["passed"]]
    if failing:
        raise SDLCError(f"stage {stage_id} cannot be signed off while checks fail: {', '.join(failing)}")
    row = StageSignoff(
        project_id=p.id,
        stage=stage_id,
        approver=approver,
        note=note.strip(),
        evidence={"checks": checks, "phase": p.phase},
    )
    s.add(row)
    s.flush()
    return {
        "stage": stage_id,
        "approver": approver,
        "signed_at": row.created_at.isoformat(),
        "checks": checks,
    }


def _state(checks: list[dict[str, Any]], signed: StageSignoff | None) -> str:
    passing = all(c["passed"] for c in checks)
    if signed is not None:
        return "signed_off" if passing else "reopened"
    return "ready_for_signoff" if passing else "in_progress"


def status(s: Session, p: Project) -> dict[str, Any]:
    flow = _flow(s, p)
    signed = _signoffs(s, p)
    phase_i = PHASES.index(p.phase)
    stages: list[dict[str, Any]] = []
    for st in STAGES:
        checks = check_stage(s, p, st)
        state = _state(checks, signed.get(st.id))
        if state == "in_progress" and PHASES.index(st.phase) > phase_i:
            state = "not_started" if not any(c["passed"] for c in checks) else "in_progress"
        so = signed.get(st.id)
        stages.append(
            {
                "stage": st.id,
                "team": st.team,
                "phase": st.phase,
                "goal": st.goal,
                "owner": (flow.owners.get(st.id) if flow else None) or None,
                "approver_role": st.approver,
                "state": state,
                "checks": checks,
                "passed": sum(1 for c in checks if c["passed"]),
                "total": len(checks),
                "signed_off": (
                    {"by": so.approver, "at": so.created_at.isoformat(), "note": so.note} if so else None
                ),
            }
        )
    blocking = [x for x in stages if x["phase"] == p.phase and x["state"] != "signed_off"]
    nxt: list[str] = []
    for x in stages:
        if x["state"] in ("in_progress", "reopened") and PHASES.index(x["phase"]) <= phase_i + 1:
            nxt += [f"{x['stage']}: {c['check']} -> {c['next']}" for c in x["checks"] if not c["passed"]]
        elif x["state"] == "ready_for_signoff":
            nxt.append(f"{x['stage']}: ask the {x['approver_role']} to sign off (flow_signoff)")
    return {
        "started": flow is not None,
        "phase": p.phase,
        "stages": stages,
        "phase_exit_blocked_by": [x["stage"] for x in blocking] if flow else [],
        "next_actions": nxt[:25],
    }


def phase_signed_off(s: Session, p: Project) -> tuple[bool, Any]:
    """Gate rule: once the flow is started, every stage working in the current phase is signed off and its
    checks still pass."""
    if _flow(s, p) is None:
        return True, {"note": "delivery flow not started"}
    st = status(s, p)
    here = [x for x in st["stages"] if x["phase"] == p.phase]
    if not here:
        return True, {"note": f"no team stage in phase {p.phase}"}
    missing = [f"{x['stage']} ({x['state']})" for x in here if x["state"] != "signed_off"]
    return not missing, {"stages": [x["stage"] for x in here], "not_signed_off": missing}


_ICON = {
    "signed_off": "[x] signed off",
    "ready_for_signoff": "[~] ready for sign-off",
    "in_progress": "[ ] in progress",
    "reopened": "[!] reopened",
    "not_started": "[ ] not started",
}


def board(s: Session, workspace: Workspace, p: Project) -> dict[str, Any]:
    """Write docs/delivery/status.md: the status board."""
    st = status(s, p)
    now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        f"# Delivery status: {p.name}",
        "",
        f"Phase: **{p.phase}**. Updated {now} by SDLC Forge.",
        "",
        "| Stage | Team | Owner | Phase | Checks | State | Sign-off |",
        "|---|---|---|---|---|---|---|",
    ]
    for x in st["stages"]:
        so = x["signed_off"]
        signed = f"{so['by']}, {so['at'][:10]}" if so else "-"
        lines.append(
            f"| {x['stage']} | {x['team']} | {x['owner'] or '-'} | {x['phase']} | "
            f"{x['passed']}/{x['total']} | {_ICON[x['state']]} | {signed} |"
        )
    lines += ["", "## Next actions", ""]
    lines += [f"- {a}" for a in st["next_actions"]] or ["- None."]
    lines += ["", "## Checks per stage", ""]
    for x in st["stages"]:
        lines += [f"### {x['stage']}: {x['goal']}", ""]
        lines += [f"- [{'x' if c['passed'] else ' '}] {c['check']}" for c in x["checks"]]
        lines.append("")
    path = workspace.project_path(p.slug, "docs/delivery/status.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    return {**st, "file": workspace.relative(path)}
