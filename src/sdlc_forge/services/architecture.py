"""Architecture: ADRs (MADR files), components (C4 model), diagrams, NFR -> design measures."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.templates import render
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import ArchitectureDecision, Component, Project, Requirement
from sdlc_forge.services.common import NotFoundError, clean_list, get_by_key, to_dict

ADR_STATUSES = ("proposed", "accepted", "rejected", "deprecated", "superseded")
COMPONENT_KINDS = (
    "person",
    "frontend",
    "service",
    "worker",
    "database",
    "cache",
    "queue",
    "storage",
    "gateway",
    "external",
)
_INTERNAL_KINDS = {"frontend", "service", "worker", "database", "cache", "queue", "storage", "gateway"}
_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9 _.-]{0,99}$")


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "decision"


# ---- ADRs ----------------------------------------------------------------------


def _get_adr(s: Session, project: Project, number: int) -> ArchitectureDecision:
    adr = s.scalar(
        select(ArchitectureDecision).where(
            ArchitectureDecision.project_id == project.id, ArchitectureDecision.number == number
        )
    )
    if adr is None:
        raise NotFoundError(f"ADR {number} not found in project {project.slug}")
    return adr


def adr_dict(adr: ArchitectureDecision) -> dict[str, Any]:
    d = to_dict(adr)
    d["id_label"] = f"ADR-{adr.number:04d}"
    d["file"] = f"docs/adr/{adr.number:04d}-{_slug(adr.title)}.md"
    return d


def _write_adr_files(s: Session, workspace: Workspace, project: Project) -> list[str]:
    """(Re)write every ADR file and the index. ADR files are generated from the database."""
    adrs = list(
        s.scalars(
            select(ArchitectureDecision)
            .where(ArchitectureDecision.project_id == project.id)
            .order_by(ArchitectureDecision.number)
        )
    )
    written = []
    for adr in adrs:
        d = adr_dict(adr)
        content = render("docs/adr.md.j2", adr=d, project=project)
        res = workspace.write_text(workspace.project_path(project.slug, d["file"]), content)
        written.append(res.path)
    index = render("docs/adr_index.md.j2", adrs=[adr_dict(a) for a in adrs], project=project)
    written.append(
        workspace.write_text(workspace.project_path(project.slug, "docs/adr/README.md"), index).path
    )
    return written


def create_adr(
    s: Session,
    workspace: Workspace,
    project: Project,
    *,
    title: str,
    context: str,
    decision: str,
    consequences: str,
    alternatives: list[dict[str, Any]] | None,
    status: str,
    deciders: list[str] | None,
    requirement_keys: list[str] | None,
) -> dict[str, Any]:
    if not title.strip():
        raise SDLCError("ADR title is required")
    if status not in ("proposed", "accepted"):
        raise SDLCError("a new ADR is 'proposed' or 'accepted'")
    for k in requirement_keys or []:
        get_by_key(s, Requirement, project, k)
    number = (
        s.scalar(
            select(func.max(ArchitectureDecision.number)).where(ArchitectureDecision.project_id == project.id)
        )
        or 0
    ) + 1
    adr = ArchitectureDecision(
        project_id=project.id,
        number=number,
        title=title.strip(),
        status=status,
        context=context.strip(),
        decision=decision.strip(),
        consequences=consequences.strip(),
        alternatives=alternatives or [],
        deciders=clean_list(deciders),
        decided_on=datetime.now(UTC).date() if status == "accepted" else None,
        requirement_keys=[k.upper() for k in requirement_keys or []],
    )
    s.add(adr)
    s.flush()
    files = _write_adr_files(s, workspace, project)
    out = adr_dict(adr)
    out["files_written"] = files
    if status == "accepted" and not (context.strip() and decision.strip() and consequences.strip()):
        out["warnings"] = ["accepted ADRs should have context, decision and consequences"]
    return out


def update_adr(
    s: Session, workspace: Workspace, project: Project, number: int, changes: dict[str, Any]
) -> dict[str, Any]:
    adr = _get_adr(s, project, number)
    allowed = {
        "title",
        "status",
        "context",
        "decision",
        "consequences",
        "alternatives",
        "deciders",
        "requirement_keys",
    }
    unknown = set(changes) - allowed
    if unknown:
        raise SDLCError(f"cannot update field(s): {', '.join(sorted(unknown))}")
    if adr.status in ("superseded", "rejected", "deprecated") and changes.get("status") not in (
        None,
        adr.status,
    ):
        raise SDLCError(f"ADR {number} is {adr.status}; record a new decision instead (adr_supersede)")
    if changes.get("status") == "superseded":
        raise SDLCError("use adr_supersede to supersede an ADR")
    if changes.get("status") == "accepted":
        ctx = changes.get("context", adr.context)
        dec = changes.get("decision", adr.decision)
        con = changes.get("consequences", adr.consequences)
        if not (ctx and dec and con):
            raise SDLCError("an ADR needs context, decision and consequences before it can be accepted")
        adr.decided_on = datetime.now(UTC).date()
    if "requirement_keys" in changes:
        for k in changes["requirement_keys"]:
            get_by_key(s, Requirement, project, k)
        changes["requirement_keys"] = [k.upper() for k in changes["requirement_keys"]]
    for k, v in changes.items():
        setattr(adr, k, v)
    s.flush()
    out = adr_dict(adr)
    out["files_written"] = _write_adr_files(s, workspace, project)
    return out


def supersede_adr(
    s: Session,
    workspace: Workspace,
    project: Project,
    number: int,
    *,
    title: str,
    context: str,
    decision: str,
    consequences: str,
    deciders: list[str] | None,
) -> dict[str, Any]:
    old = _get_adr(s, project, number)
    if old.status != "accepted":
        raise SDLCError(f"only an accepted ADR can be superseded (ADR {number} is {old.status})")
    new = create_adr(
        s,
        workspace,
        project,
        title=title,
        context=context,
        decision=decision,
        consequences=consequences,
        alternatives=None,
        status="accepted",
        deciders=deciders,
        requirement_keys=old.requirement_keys,
    )
    created = _get_adr(s, project, new["number"])
    created.supersedes = old.number
    old.status = "superseded"
    old.superseded_by = created.number
    s.flush()
    files = _write_adr_files(s, workspace, project)
    return {"superseded": adr_dict(old), "new": adr_dict(created), "files_written": files}


def list_adrs(s: Session, project: Project, status: str | None) -> list[dict[str, Any]]:
    stmt = select(ArchitectureDecision).where(ArchitectureDecision.project_id == project.id)
    if status:
        stmt = stmt.where(ArchitectureDecision.status == status)
    return [adr_dict(a) for a in s.scalars(stmt.order_by(ArchitectureDecision.number))]


# ---- components ----------------------------------------------------------------


def _component(s: Session, project: Project, name: str) -> Component:
    c = s.scalar(select(Component).where(Component.project_id == project.id, Component.name == name))
    if c is None:
        raise NotFoundError(f"component {name!r} not found in project {project.slug}")
    return c


def upsert_component(
    s: Session,
    project: Project,
    *,
    name: str,
    kind: str,
    technology: str,
    description: str,
    responsibilities: list[str] | None,
    relations: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    if not _NAME_RE.match(name):
        raise SDLCError(f"invalid component name {name!r}")
    if kind not in COMPONENT_KINDS:
        raise SDLCError(f"kind must be one of {', '.join(COMPONENT_KINDS)}")
    rels = []
    for r in relations or []:
        to = str(r.get("to", "")).strip()
        if not to:
            raise SDLCError("each relation needs 'to' (a component name)")
        if to == name:
            raise SDLCError("a component cannot relate to itself")
        rels.append({"to": to, "label": str(r.get("label", "uses")), "protocol": str(r.get("protocol", ""))})
    c = s.scalar(select(Component).where(Component.project_id == project.id, Component.name == name))
    created = c is None
    if c is None:
        c = Component(project_id=project.id, name=name)
        s.add(c)
    c.kind, c.technology, c.description = kind, technology.strip(), description.strip()
    c.responsibilities = clean_list(responsibilities)
    c.relations = rels
    s.flush()
    out = to_dict(c)
    out["created"] = created
    names = set(s.scalars(select(Component.name).where(Component.project_id == project.id)))
    missing = sorted({r["to"] for r in rels} - names)
    if missing:
        out["warnings"] = [f"relation target(s) not defined yet: {', '.join(missing)}"]
    return out


def remove_component(s: Session, project: Project, name: str) -> dict[str, Any]:
    c = _component(s, project, name)
    s.delete(c)
    s.flush()
    dangling = [
        o.name
        for o in s.scalars(select(Component).where(Component.project_id == project.id))
        if any(r["to"] == name for r in o.relations)
    ]
    return {"removed": name, "still_referenced_by": dangling}


def list_components(s: Session, project: Project) -> list[dict[str, Any]]:
    order = {k: i for i, k in enumerate(COMPONENT_KINDS)}
    comps = s.scalars(select(Component).where(Component.project_id == project.id)).all()
    return [to_dict(c) for c in sorted(comps, key=lambda c: (order.get(c.kind, 99), c.name.lower()))]


# ---- diagrams (Mermaid flowcharts in C4 style) ----------------------------------

_SHAPES = {
    "person": ('(["', '"])'),
    "database": ('[("', '")]'),
    "cache": ('[("', '")]'),
    "queue": ('[["', '"]]'),
    "storage": ('[("', '")]'),
    "external": ('["', '"]'),
    "frontend": ('["', '"]'),
    "service": ('["', '"]'),
    "worker": ('["', '"]'),
    "gateway": ('{{"', '"}}'),
}


def _node_id(name: str) -> str:
    return "n_" + re.sub(r"\W+", "_", name).strip("_").lower()


def _label(text: str) -> str:
    return text.replace('"', "'").replace("\n", " ")


def _node(c: Component, detail: bool) -> str:
    left, right = _SHAPES.get(c.kind, ('["', '"]'))
    parts = [f"<b>{_label(c.name)}</b>"]
    if detail and c.technology:
        parts.append(f"[{_label(c.technology)}]")
    if c.description:
        parts.append(f"<small>{_label(c.description[:80])}</small>")
    return f"{_node_id(c.name)}{left}{'<br/>'.join(parts)}{right}"


def diagram(s: Session, project: Project, level: str) -> str:
    comps = list(
        s.scalars(select(Component).where(Component.project_id == project.id).order_by(Component.name))
    )
    if not comps:
        raise SDLCError("no components yet; add some with component_add")
    by_name = {c.name: c for c in comps}
    lines = ["flowchart LR"]
    system_id = "n_system_" + re.sub(r"\W+", "_", project.slug)
    if level == "context":
        people = [c for c in comps if c.kind == "person"]
        externals = [c for c in comps if c.kind == "external"]
        lines.append(f'    {system_id}["<b>{_label(project.name)}</b><br/><small>The system</small>"]')
        lines += [f"    {_node(c, False)}" for c in people + externals]
        seen: set[tuple[str, str]] = set()
        for c in comps:
            src = c.name if c.kind in ("person", "external") else None
            for r in c.relations:
                tgt = by_name.get(r["to"])
                if tgt is None:
                    continue
                a = _node_id(c.name) if src else system_id
                b = _node_id(tgt.name) if tgt.kind in ("person", "external") else system_id
                if a == b or (a, b) in seen:
                    continue
                seen.add((a, b))
                lines.append(f'    {a} -->|"{_label(r["label"])}"| {b}')
        lines.append(
            f"    classDef system fill:#1168bd,stroke:#0b4884,color:#fff\n    class {system_id} system"
        )
    elif level == "container":
        outside = [c for c in comps if c.kind in ("person", "external")]
        inside = [c for c in comps if c.kind in _INTERNAL_KINDS]
        lines += [f"    {_node(c, True)}" for c in outside]
        lines.append(f'    subgraph {system_id}["{_label(project.name)}"]')
        lines += [f"        {_node(c, True)}" for c in inside]
        lines.append("    end")
        for c in comps:
            for r in c.relations:
                if r["to"] not in by_name:
                    continue
                label = r["label"] + (f" [{r['protocol']}]" if r.get("protocol") else "")
                lines.append(f'    {_node_id(c.name)} -->|"{_label(label)}"| {_node_id(r["to"])}')
        if inside:
            lines.append("    classDef internal fill:#438dd5,stroke:#2e6295,color:#fff")
            lines.append("    class " + ",".join(_node_id(c.name) for c in inside) + " internal")
    else:
        raise SDLCError("level must be 'context' or 'container'")
    if any(c.kind == "person" for c in comps):
        lines.append("    classDef person fill:#08427b,stroke:#052e56,color:#fff")
        lines.append(
            "    class " + ",".join(_node_id(c.name) for c in comps if c.kind == "person") + " person"
        )
    if any(c.kind == "external" for c in comps):
        lines.append("    classDef external fill:#999,stroke:#6b6b6b,color:#fff")
        lines.append(
            "    class " + ",".join(_node_id(c.name) for c in comps if c.kind == "external") + " external"
        )
    return "\n".join(lines) + "\n"


# ---- NFRs -> design measures ------------------------------------------------------

NFR_MEASURES: dict[str, list[str]] = {
    "performance": [
        "Database indexes for every filtered/sorted column on hot queries",
        "Pagination on all list endpoints (limit/offset or cursor)",
        "Avoid N+1 queries (eager loading via selectinload/joinedload)",
        "Cache read-heavy data (e.g. Redis) with explicit TTL and invalidation",
        "Async I/O in the API (async SQLAlchemy, async HTTP clients)",
        "Load test (k6) against the stated latency/throughput target in staging",
    ],
    "security": [
        "Authentication with short-lived JWT access tokens and refresh rotation (or OAuth2/OIDC)",
        "Role-based authorization checked on every endpoint",
        "Password hashing with argon2id; account lockout or rate limiting on login",
        "Input validation with Pydantic schemas; parameterised SQL via the ORM",
        "Security headers (CSP, HSTS, X-Frame-Options), secure cookie flags, CORS allowlist",
        "Secrets in a vault/env, never in code; secret scanning in CI",
        "Dependency and container vulnerability scanning in CI (pip-audit, npm audit, trivy)",
        "TLS for all external traffic",
    ],
    "availability": [
        "Health (/healthz) and readiness (/readyz) endpoints used by the orchestrator",
        "At least two API replicas behind a load balancer; rolling or blue-green deploys",
        "Automated daily database backups with tested restore (DR drill)",
        "Graceful shutdown and retries with backoff for transient failures",
        "Uptime monitoring and alerting on SLO burn",
    ],
    "scalability": [
        "Stateless API instances (session state in DB/cache), horizontal autoscaling",
        "Background jobs on a queue for slow work",
        "Connection pooling sized to the database limits",
    ],
    "usability": [
        "Design system / component library",
        "Usability testing of key flows",
        "Clear error messages",
    ],
    "accessibility": [
        "WCAG 2.2 AA: semantic HTML, labels, focus order, contrast",
        "Automated axe checks in CI and manual screen-reader pass",
    ],
    "compliance": [
        "Data inventory and retention policy",
        "Audit log of security-relevant actions",
        "Data subject request process (export/delete) where GDPR applies",
    ],
    "maintainability": [
        "Layered architecture (router -> service -> repository)",
        "Lint, type-check and coverage gates in CI",
        "ADRs for significant decisions",
    ],
    "portability": ["Containerised services (Docker)", "12-factor configuration via environment"],
    "observability": [
        "Structured JSON logs with request IDs",
        "RED metrics (Prometheus) and dashboards",
        "Distributed tracing (OpenTelemetry)",
    ],
    "data": [
        "Schema migrations (Alembic) reviewed for destructive changes",
        "Backups and point-in-time recovery",
    ],
}


def nfr_checklist(s: Session, project: Project) -> dict[str, Any]:
    nfrs = list(
        s.scalars(
            select(Requirement)
            .where(
                Requirement.project_id == project.id,
                Requirement.type == "non_functional",
                Requirement.status != "rejected",
            )
            .order_by(Requirement.key)
        )
    )
    items = []
    for r in nfrs:
        items.append(
            {
                "requirement": r.key,
                "title": r.title,
                "category": r.nfr_category,
                "priority": r.priority,
                "addressed": bool(r.design_measures),
                "design_measures": r.design_measures,
                "suggested_measures": NFR_MEASURES.get(r.nfr_category or "", []),
            }
        )
    unaddressed_must = [i["requirement"] for i in items if i["priority"] == "must" and not i["addressed"]]
    return {
        "items": items,
        "unaddressed_must": unaddressed_must,
        "note": "Record how each NFR is met with nfr_address; MUST NFRs must be addressed to leave design.",
    }


def nfr_address(s: Session, project: Project, key: str, measures: list[str], append: bool) -> dict[str, Any]:
    r = get_by_key(s, Requirement, project, key)
    if r.type != "non_functional":
        raise SDLCError(f"{r.key} is not a non-functional requirement")
    new = clean_list(measures)
    r.design_measures = (
        [*r.design_measures, *[m for m in new if m not in r.design_measures]] if append else new
    )
    s.flush()
    return {"requirement": r.key, "design_measures": r.design_measures}


def today() -> date:
    return datetime.now(UTC).date()
