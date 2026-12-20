"""Phase gates: exit criteria a project must meet before moving to the next lifecycle phase.

Each rule is a function that inspects the database (and the project's recorded evidence) and returns
pass/fail plus evidence. A failing gate can still be passed with a recorded override reason.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.db.models import (
    ArchitectureDecision,
    Component,
    GateEvaluation,
    Project,
    Requirement,
    Sprint,
    Stakeholder,
    Threat,
)
from sdlc_forge.services import gate_evidence as ev
from sdlc_forge.services import requirements as req_service
from sdlc_forge.services.common import PHASES, REQUIRED_NFR_CATEGORIES

MIN_VISION_CHARS = 30


@dataclass(frozen=True)
class Rule:
    id: str
    description: str
    check: Callable[[Session, Project], tuple[bool, Any]]


# ---- inception -> requirements -------------------------------------------------


def _has_vision(s: Session, p: Project) -> tuple[bool, Any]:
    n = len(p.vision.strip())
    return n >= MIN_VISION_CHARS, {"vision_chars": n, "minimum": MIN_VISION_CHARS}


def _has_stakeholder(s: Session, p: Project) -> tuple[bool, Any]:
    names = s.scalars(select(Stakeholder.name).where(Stakeholder.project_id == p.id)).all()
    return bool(names), {"stakeholders": list(names)}


def _has_decision_maker(s: Session, p: Project) -> tuple[bool, Any]:
    rows = s.execute(
        select(Stakeholder.name, Stakeholder.role).where(
            Stakeholder.project_id == p.id, Stakeholder.role.in_(["client", "product_owner", "sponsor"])
        )
    ).all()
    return bool(rows), {"decision_makers": [f"{n} ({r})" for n, r in rows]}


def _has_accountable(s: Session, p: Project) -> tuple[bool, Any]:
    rows = s.scalars(
        select(Stakeholder.name).where(Stakeholder.project_id == p.id, Stakeholder.raci == "A")
    ).all()
    return bool(rows), {"accountable": list(rows)}


# ---- requirements -> design ------------------------------------------------------


def _active_reqs(s: Session, p: Project) -> list[Requirement]:
    return [
        r
        for r in s.scalars(select(Requirement).where(Requirement.project_id == p.id))
        if r.status != "rejected" and r.priority != "wont"
    ]


def _has_functional(s: Session, p: Project) -> tuple[bool, Any]:
    n = sum(1 for r in _active_reqs(s, p) if r.type == "functional")
    return n > 0, {"functional_requirements": n}


def _must_have_criteria(s: Session, p: Project) -> tuple[bool, Any]:
    missing = sorted(r.key for r in _active_reqs(s, p) if r.priority == "must" and not r.acceptance_criteria)
    return not missing, {"must_without_acceptance_criteria": missing}


def _must_approved(s: Session, p: Project) -> tuple[bool, Any]:
    pending = sorted(r.key for r in _active_reqs(s, p) if r.priority == "must" and r.status == "draft")
    return not pending, {"must_still_draft": pending}


def _nfr_categories(s: Session, p: Project) -> tuple[bool, Any]:
    present = {r.nfr_category for r in _active_reqs(s, p) if r.type == "non_functional"}
    missing = [c for c in REQUIRED_NFR_CATEGORIES if c not in present]
    return not missing, {"required": list(REQUIRED_NFR_CATEGORIES), "missing": missing}


def _validation_clean(s: Session, p: Project) -> tuple[bool, Any]:
    report = req_service.validate(s, p)
    errors = [i for i in report["issues"] if i["severity"] == "error"]
    return not errors, {
        "errors": errors[:20],
        "error_count": len(errors),
        "warning_count": report["counts"]["warning"],
    }


# ---- design -> implementation ------------------------------------------------------


def _adr_accepted(s: Session, p: Project) -> tuple[bool, Any]:
    rows = s.execute(
        select(ArchitectureDecision.number, ArchitectureDecision.title).where(
            ArchitectureDecision.project_id == p.id, ArchitectureDecision.status == "accepted"
        )
    ).all()
    return bool(rows), {"accepted": [f"ADR-{n:04d} {t}" for n, t in rows]}


def _architecture_defined(s: Session, p: Project) -> tuple[bool, Any]:
    comps = s.scalars(select(Component).where(Component.project_id == p.id)).all()
    internal = [c for c in comps if c.kind not in ("person", "external")]
    no_tech = sorted(c.name for c in internal if not c.technology)
    return bool(internal) and not no_tech, {"system_components": len(internal), "without_technology": no_tech}


def _data_model_valid(s: Session, p: Project) -> tuple[bool, Any]:
    from sdlc_forge.services import datamodel

    report = datamodel.validate(s, p)
    errors = [i for i in report["issues"] if i["severity"] == "error"]
    return not errors, {"entities": report["entities"], "errors": errors[:20]}


def _api_valid(s: Session, p: Project) -> tuple[bool, Any]:
    from sdlc_forge.services import api

    report = api.lint(s, p)
    errors = [i for i in report["issues"] if i["severity"] == "error"]
    return not errors, {"endpoints": report["endpoints"], "errors": errors[:20]}


def _threat_model(s: Session, p: Project) -> tuple[bool, Any]:
    from sdlc_forge.services import threats

    total = len(s.scalars(select(Threat.id).where(Threat.project_id == p.id)).all())
    high_open = threats.open_high(s, p)
    return total > 0 and not high_open, {
        "threats": total,
        "open_high_threats": high_open,
        "threshold_score": threats.HIGH_SCORE,
    }


def _nfrs_addressed(s: Session, p: Project) -> tuple[bool, Any]:
    missing = sorted(
        r.key
        for r in _active_reqs(s, p)
        if r.type == "non_functional" and r.priority == "must" and not r.design_measures
    )
    return not missing, {"must_nfrs_without_design_measures": missing}


def _stories_designed(s: Session, p: Project) -> tuple[bool, Any]:
    from sdlc_forge.services import proposal

    cov = proposal.coverage(s, None, p)
    gaps = [g for g in cov["gaps"] if g["blocking_design"]]
    return not gaps, {**cov["summary"], "gaps": gaps[:20]}


def _acceptance_passed(s: Session, p: Project) -> tuple[bool, Any]:
    from sdlc_forge.services import acceptance

    st = acceptance.status(s, p)
    if not st["stories"]:
        return True, {"note": "no MUST story with acceptance criteria"}
    return not st["gaps"], {"last_run": st["last_run"], "gaps": st["gaps"][:20]}


def _ux_designed(s: Session, p: Project) -> tuple[bool, Any]:
    from sdlc_forge.services import ux

    if not ((p.stack or {}).get("frontend") or {}).get("framework"):
        return True, {"note": "the project has no frontend"}
    report = ux.review(s, p)
    errors = [i for i in report["issues"] if i["severity"] == "error"]
    ok = report["personas"] > 0 and report["screens"] > 0 and not errors
    return ok, {
        "personas": report["personas"],
        "screens": report["screens"],
        "journeys": report["journeys"],
        "errors": errors[:20],
    }


def _sprint_planned(s: Session, p: Project) -> tuple[bool, Any]:
    if p.methodology != "scrum":
        return True, {"note": f"{p.methodology} projects do not need a sprint"}
    sprints = s.scalars(select(Sprint.name).where(Sprint.project_id == p.id, Sprint.status != "closed")).all()
    return bool(sprints), {"open_sprints": list(sprints)}


GATES: dict[tuple[str, str], list[Rule]] = {
    ("inception", "requirements"): [
        Rule(
            "vision-defined",
            f"Project vision is written (at least {MIN_VISION_CHARS} characters)",
            _has_vision,
        ),
        Rule("stakeholder-identified", "At least one stakeholder is recorded", _has_stakeholder),
        Rule("decision-maker", "A client, product owner or sponsor is recorded", _has_decision_maker),
        Rule("accountable-owner", "One stakeholder is Accountable (RACI 'A')", _has_accountable),
    ],
    ("requirements", "design"): [
        Rule("functional-requirements", "At least one functional requirement exists", _has_functional),
        Rule(
            "must-have-acceptance-criteria",
            "Every MUST requirement has acceptance criteria",
            _must_have_criteria,
        ),
        Rule("must-approved", "Every MUST requirement is approved (no longer draft)", _must_approved),
        Rule(
            "nfr-coverage",
            "Non-functional requirements exist for performance, security and availability",
            _nfr_categories,
        ),
        Rule("requirements-valid", "requirement_validate reports no errors", _validation_clean),
    ],
    ("design", "implementation"): [
        Rule("adr-accepted", "At least one architecture decision (ADR) is accepted", _adr_accepted),
        Rule(
            "architecture-defined", "System components exist and each has a technology", _architecture_defined
        ),
        Rule("data-model-valid", "The data model is defined and has no validation errors", _data_model_valid),
        Rule("api-designed", "The API is designed and api_validate reports no errors", _api_valid),
        Rule(
            "threat-model",
            "A threat model exists and no high threat (score >= 12) is still open",
            _threat_model,
        ),
        Rule("nfrs-addressed", "Every MUST non-functional requirement has design measures", _nfrs_addressed),
        Rule(
            "stories-designed",
            "Every MUST story is served by an endpoint, and by a screen when the project has a frontend",
            _stories_designed,
        ),
        Rule(
            "ux-designed",
            "Personas and screens are designed and ux_review reports no errors (projects with a frontend)",
            _ux_designed,
        ),
        Rule("sprint-planned", "A sprint is planned (Scrum projects)", _sprint_planned),
    ],
    ("implementation", "testing"): [
        Rule("stories-done", "Every MUST story and every story in an active sprint is done", ev.stories_done),
        Rule(
            "endpoints-implemented",
            "No designed endpoint is still a generated stub answering 501",
            ev.endpoints_implemented,
        ),
        Rule("lint-clean", "The latest lint run has no errors (backend and frontend)", ev.lint_clean),
        Rule(
            "typecheck-clean",
            "The latest type-check has no errors (backend and frontend)",
            ev.typecheck_clean,
        ),
        Rule("unit-tests-green", "The latest backend and frontend unit tests passed", ev.unit_tests_green),
        Rule("coverage", "Backend line coverage meets the policy minimum", ev.coverage),
        Rule("no-blocking-defects", "No open S1/S2 defects", ev.no_blocking_defects),
    ],
    ("testing", "staging"): [
        Rule("api-tests-green", "The latest backend API/integration tests passed", ev.api_tests_green),
        Rule("e2e-green", "The latest end-to-end test passed (when there is a frontend)", ev.e2e_green),
        Rule(
            "dependency-audit",
            "Dependencies audited, with no open vulnerability at or above the policy threshold",
            ev.dependencies_clean,
        ),
        Rule("sast-clean", "Static analysis ran, with no open high or critical issue", ev.sast_clean),
        Rule(
            "secret-scan-clean", "Secret scan ran, with no open finding outside test code", ev.secrets_clean
        ),
        Rule(
            "migrations-reviewed",
            "No destructive migration the user has not confirmed",
            ev.migrations_reviewed,
        ),
    ],
    ("staging", "release"): [
        Rule("staging-healthy", "The latest staging deployment is healthy", ev.staging_healthy),
        Rule(
            "acceptance-passed",
            "Every criterion of every MUST story has an acceptance scenario, passing in the latest run",
            _acceptance_passed,
        ),
        Rule(
            "smoke-after-deploy",
            "A smoke test passed after the latest staging deployment",
            ev.smoke_after_deploy,
        ),
        Rule(
            "performance-target",
            "The latest load test met the performance NFR (when there is one)",
            ev.performance_target,
        ),
        Rule(
            "uat-approved",
            "The release for the current version is approved (UAT sign-off recorded)",
            ev.uat_approved,
        ),
        Rule("release-documented", "The release has a changelog and release notes", ev.release_documented),
        Rule("dast-clean", "A DAST scan found no open high-risk issues", ev.dast_clean),
    ],
    ("release", "maintenance"): [
        Rule(
            "released-and-live",
            "The current version is released and healthy in production",
            ev.released_and_live,
        ),
        Rule("no-open-major-incidents", "No open S1/S2 incidents", ev.no_open_major_incidents),
        Rule(
            "monitoring-configured", "Production monitoring and alerting are set up", ev.monitoring_configured
        ),
        Rule("backups-configured", "Scheduled production backups are set up", ev.backups_configured),
        Rule("dr-drill-recent", "A disaster-recovery drill restored a backup recently", ev.dr_drill_recent),
        Rule(
            "handover-ready",
            "The handover package for this version is complete and UAT signed off",
            ev.handover_ready,
        ),
    ],
}


def evaluate(s: Session, project: Project, to_phase: str) -> dict[str, Any]:
    if to_phase not in PHASES:
        raise SDLCError(f"unknown phase {to_phase!r}; phases: {', '.join(PHASES)}")
    frm = project.phase
    i, j = PHASES.index(frm), PHASES.index(to_phase)
    if j == i:
        raise SDLCError(f"project is already in phase {to_phase!r}")
    if j < i:
        return {
            "from": frm,
            "to": to_phase,
            "direction": "backward",
            "passed": True,
            "results": [],
            "note": "Moving back a phase has no gate, but needs an override_reason to record why.",
        }
    if j > i + 1:
        raise SDLCError(f"phases cannot be skipped: from {frm!r} the next phase is {PHASES[i + 1]!r}")
    results = []
    for rule in GATES[(frm, to_phase)]:
        ok, evidence = rule.check(s, project)
        results.append(
            {"rule": rule.id, "description": rule.description, "passed": bool(ok), "evidence": evidence}
        )
    return {
        "from": frm,
        "to": to_phase,
        "direction": "forward",
        "passed": all(r["passed"] for r in results),
        "results": results,
    }


def advance(s: Session, project: Project, to_phase: str, override_reason: str | None) -> dict[str, Any]:
    evaluation = evaluate(s, project, to_phase)
    reason = (override_reason or "").strip() or None
    backward = evaluation["direction"] == "backward"
    can_advance = (evaluation["passed"] and not backward) or reason is not None
    if reason is not None and len(reason) < 10:
        raise SDLCError("override_reason must explain why (at least 10 characters)")
    record = GateEvaluation(
        project_id=project.id,
        from_phase=project.phase,
        to_phase=to_phase,
        passed=evaluation["passed"],
        advanced=can_advance,
        results=evaluation["results"],
        override_reason=reason if (not evaluation["passed"] or backward) else None,
    )
    s.add(record)
    if can_advance:
        project.phase = to_phase
    s.flush()
    evaluation["advanced"] = can_advance
    evaluation["phase"] = project.phase
    evaluation["evaluation_id"] = record.id
    if not can_advance:
        failing = [r["rule"] for r in evaluation["results"] if not r["passed"]]
        evaluation["next_step"] = (
            "Moving back needs an override_reason."
            if backward
            else f"Gate failed ({', '.join(failing)}). Fix the failing rules, or (only with the user's "
            "agreement) "
            "call again with override_reason explaining why it is acceptable."
        )
    elif reason and not backward:
        evaluation["overridden"] = True
    return evaluation


def describe(project: Project | None = None) -> list[dict[str, Any]]:
    out = []
    for (frm, to), rules in GATES.items():
        out.append(
            {
                "transition": f"{frm} -> {to}",
                "current": project is not None and project.phase == frm,
                "rules": [{"rule": r.id, "description": r.description} for r in rules],
            }
        )
    return out


def _stages_signed_off(s: Session, p: Project) -> tuple[bool, Any]:
    from sdlc_forge.services import flow

    return flow.phase_signed_off(s, p)


# With the delivery flow started (flow_start), leaving a phase also needs the sign-off of its team stages.
for _rules in GATES.values():
    _rules.append(
        Rule(
            "stages-signed-off",
            "Every team stage of this phase is signed off (only once the delivery flow is started)",
            _stages_signed_off,
        )
    )
