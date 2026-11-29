"""Design review: combines every design check into one report, and renders the architecture document."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.templates import render
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import (
    ApiEndpoint,
    ArchitectureDecision,
    Component,
    DataEntity,
    Project,
    Requirement,
)
from sdlc_forge.services import api, architecture, datamodel, threats

REVIEW_QUESTIONS = [
    "Does each component have a single clear responsibility, and are its boundaries the right ones?",
    "Which decisions would be expensive to reverse? Is each one captured in an accepted ADR?",
    "Does the data model support every MUST requirement without awkward workarounds?",
    "Are ownership / multi-tenancy rules clear for every entity (who may read and change it)?",
    "What happens when each dependency (database, cache, external API) is slow or down?",
    "How is the system deployed, configured per environment, and rolled back?",
    "How will we know in production that it works (logs, metrics, alerts, SLOs)?",
    "What is the cost of running it at the expected load?",
]


def _f(sev: str, area: str, msg: str) -> dict[str, str]:
    return {"severity": sev, "area": area, "message": msg}


def review(s: Session, project: Project) -> dict[str, Any]:
    findings: list[dict[str, str]] = []
    comps = list(s.scalars(select(Component).where(Component.project_id == project.id)))
    internal = [c for c in comps if c.kind not in ("person", "external")]
    if not internal:
        findings.append(_f("error", "architecture", "no system components (frontend, service, database...)"))
    for c in internal:
        if not c.technology:
            findings.append(_f("warning", "architecture", f"component {c.name!r} has no technology chosen"))
        if not c.responsibilities:
            findings.append(
                _f("info", "architecture", f"component {c.name!r} has no responsibilities listed")
            )
    linked = {c.name for c in comps if c.relations} | {r["to"] for c in comps for r in c.relations}
    for c in comps:
        if c.name not in linked and len(comps) > 1:
            findings.append(_f("warning", "architecture", f"component {c.name!r} has no relations"))
    names = {c.name for c in comps}
    for c in comps:
        for r in c.relations:
            if r["to"] not in names:
                findings.append(_f("error", "architecture", f"{c.name!r} relates to undefined {r['to']!r}"))

    adrs = list(s.scalars(select(ArchitectureDecision).where(ArchitectureDecision.project_id == project.id)))
    if not any(a.status == "accepted" for a in adrs):
        findings.append(_f("error", "decisions", "no accepted ADR"))
    for a in adrs:
        if a.status == "proposed":
            findings.append(_f("warning", "decisions", f"ADR-{a.number:04d} {a.title!r} is still proposed"))

    dm = datamodel.validate(s, project)
    for i in dm["issues"]:
        findings.append(_f(i["severity"], "data model", f"{i['entity'] or '-'}: {i['message']}"))
    al = api.lint(s, project)
    for i in al["issues"]:
        if i["severity"] != "info":
            findings.append(_f(i["severity"], "api", f"{i['route'] or '-'}: {i['message']}"))

    eps = list(s.scalars(select(ApiEndpoint).where(ApiEndpoint.project_id == project.id)))
    used_entities = {
        str(v).split(".")[0] for e in eps for v in (e.request_body, e.response) if isinstance(v, str)
    }
    for e in s.scalars(select(DataEntity).where(DataEntity.project_id == project.id)):
        if e.name not in used_entities:
            findings.append(_f("info", "api", f"entity {e.name} is not exposed by any endpoint"))

    covered = {k for e in eps for k in e.requirement_keys} | {
        k for a in adrs if a.status == "accepted" for k in a.requirement_keys
    }
    for req in s.scalars(
        select(Requirement).where(
            Requirement.project_id == project.id,
            Requirement.type == "functional",
            Requirement.priority == "must",
            Requirement.status != "rejected",
        )
    ):
        if req.key not in covered:
            findings.append(
                _f(
                    "warning",
                    "coverage",
                    f"MUST requirement {req.key} is not linked to any endpoint or accepted ADR",
                )
            )

    nfr = architecture.nfr_checklist(s, project)
    for key in nfr["unaddressed_must"]:
        findings.append(_f("error", "nfr", f"MUST NFR {key} has no design measures (nfr_address)"))
    high = threats.open_high(s, project)
    if high:
        findings.append(_f("error", "security", f"open high threats: {', '.join(high)}"))
    has_threats = bool(threats.list_threats(s, project, status=None, category=None, min_score=0))
    if not has_threats:
        findings.append(_f("error", "security", "no threat model (threat_model_generate)"))

    counts = {sev: sum(1 for f in findings if f["severity"] == sev) for sev in ("error", "warning", "info")}
    order = {"error": 0, "warning": 1, "info": 2}
    return {
        "ready": counts["error"] == 0,
        "counts": counts,
        "findings": sorted(findings, key=lambda f: (order[f["severity"]], f["area"])),
        "questions_for_reviewers": REVIEW_QUESTIONS,
    }


def architecture_document(
    s: Session, workspace: Workspace, project: Project, *, dry_run: bool
) -> dict[str, Any]:
    comps = architecture.list_components(s, project)
    if not comps:
        raise SDLCError("no components yet; add some with component_add")
    try:
        erd = datamodel.er_diagram(s, project)
    except SDLCError:
        erd = None
    ctx = {
        "project": project,
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
        "context_diagram": architecture.diagram(s, project, "context"),
        "container_diagram": architecture.diagram(s, project, "container"),
        "components": comps,
        "adrs": architecture.list_adrs(s, project, None),
        "erd": erd,
        "endpoints": api.list_endpoints(s, project),
        "nfr": architecture.nfr_checklist(s, project)["items"],
        "threats": threats.list_threats(s, project, status=None, category=None, min_score=0),
        "review": review(s, project),
    }
    content = render("docs/architecture.md.j2", **ctx)
    res = workspace.write_text(
        workspace.project_path(project.slug, "docs/architecture/README.md"), content, dry_run=dry_run
    )
    threat_doc = render("docs/threat_model.md.j2", **ctx)
    res2 = workspace.write_text(
        workspace.project_path(project.slug, "docs/security/threat-model.md"), threat_doc, dry_run=dry_run
    )
    return {
        "files": [res.path, res2.path],
        "written": res.written,
        "review_ready": ctx["review"]["ready"],
        "diff": res.diff if dry_run else None,
    }
