"""Requirements engineering: stakeholders, requirements, validation (linting), traceability."""

from __future__ import annotations

import difflib
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.db.models import Project, Requirement, Stakeholder, UserStory
from sdlc_forge.services.common import (
    PRIORITY_ORDER,
    REQUIRED_NFR_CATEGORIES,
    NotFoundError,
    clean_list,
    get_by_key,
    next_key,
    to_dict,
)

# ---- stakeholders --------------------------------------------------------


def add_stakeholder(
    s: Session, project: Project, *, name: str, role: str, raci: str, contact: str | None, notes: str
) -> dict[str, Any]:
    if not name.strip():
        raise SDLCError("stakeholder name is required")
    st = Stakeholder(
        project_id=project.id, name=name.strip(), role=role, raci=raci, contact=contact, notes=notes
    )
    s.add(st)
    s.flush()
    return to_dict(st)


def list_stakeholders(s: Session, project: Project) -> list[dict[str, Any]]:
    return [to_dict(x) for x in project.stakeholders]


def remove_stakeholder(s: Session, project: Project, stakeholder_id: str) -> dict[str, Any]:
    st = s.get(Stakeholder, stakeholder_id)
    if st is None or st.project_id != project.id:
        raise NotFoundError(f"stakeholder {stakeholder_id} not found in project {project.slug}")
    s.delete(st)
    return {"removed": stakeholder_id}


# ---- requirements ----------------------------------------------------------


def _check_type(type_: str, nfr_category: str | None) -> None:
    if type_ == "non_functional" and not nfr_category:
        raise SDLCError("non_functional requirements need an nfr_category (e.g. performance, security)")
    if type_ != "non_functional" and nfr_category:
        raise SDLCError("nfr_category is only allowed for non_functional requirements")


def add_requirement(
    s: Session,
    project: Project,
    *,
    type_: str,
    title: str,
    description: str,
    priority: str,
    acceptance_criteria: list[str] | None,
    nfr_category: str | None,
    source: str | None,
    rationale: str,
) -> dict[str, Any]:
    if not title.strip():
        raise SDLCError("requirement title is required")
    _check_type(type_, nfr_category)
    req = Requirement(
        project_id=project.id,
        key=next_key(s, project, "REQ"),
        type=type_,
        nfr_category=nfr_category,
        title=title.strip(),
        description=description.strip(),
        priority=priority,
        status="draft",
        acceptance_criteria=clean_list(acceptance_criteria),
        source=source,
        rationale=rationale,
    )
    s.add(req)
    s.flush()
    return to_dict(req)


def update_requirement(s: Session, project: Project, key: str, changes: dict[str, Any]) -> dict[str, Any]:
    req = get_by_key(s, Requirement, project, key)
    allowed = {
        "title",
        "description",
        "priority",
        "status",
        "acceptance_criteria",
        "nfr_category",
        "type",
        "source",
        "rationale",
    }
    unknown = set(changes) - allowed
    if unknown:
        raise SDLCError(f"cannot update field(s): {', '.join(sorted(unknown))}")
    if "acceptance_criteria" in changes:
        changes["acceptance_criteria"] = clean_list(changes["acceptance_criteria"])
    new_type = changes.get("type", req.type)
    new_cat = changes.get("nfr_category", req.nfr_category)
    _check_type(new_type, new_cat)
    new_priority = changes.get("priority", req.priority)
    criteria = changes.get("acceptance_criteria", req.acceptance_criteria)
    if changes.get("status") == "approved" and new_priority in ("must", "should") and not criteria:
        raise SDLCError(f"{req.key} cannot be approved without acceptance criteria")
    for k, v in changes.items():
        setattr(req, k, v)
    s.flush()
    return to_dict(req)


def list_requirements(
    s: Session,
    project: Project,
    *,
    type_: str | None,
    priority: str | None,
    status: str | None,
    search: str | None,
) -> list[dict[str, Any]]:
    stmt = select(Requirement).where(Requirement.project_id == project.id).order_by(Requirement.key)
    if type_:
        stmt = stmt.where(Requirement.type == type_)
    if priority:
        stmt = stmt.where(Requirement.priority == priority)
    if status:
        stmt = stmt.where(Requirement.status == status)
    rows = list(s.scalars(stmt))
    if search:
        q = search.lower()
        rows = [r for r in rows if q in r.title.lower() or q in r.description.lower()]
    return [to_dict(r) for r in rows]


def get_requirement(s: Session, project: Project, key: str) -> dict[str, Any]:
    req = get_by_key(s, Requirement, project, key)
    out = to_dict(req)
    stories = s.scalars(
        select(UserStory).where(UserStory.project_id == project.id, UserStory.requirements.any(id=req.id))
    ).all()
    out["stories"] = [{"key": st.key, "title": st.title, "status": st.status} for st in stories]
    return out


# ---- validation ------------------------------------------------------------

AMBIGUOUS_TERMS = (
    "fast",
    "quick",
    "quickly",
    "user-friendly",
    "user friendly",
    "easy",
    "easily",
    "simple",
    "intuitive",
    "efficient",
    "flexible",
    "robust",
    "scalable",
    "seamless",
    "seamlessly",
    "state-of-the-art",
    "modern",
    "as appropriate",
    "as needed",
    "if possible",
    "etc",
    "and/or",
    "approximately",
    "minimal",
    "maximize",
    "minimize",
    "optimal",
    "adequate",
    "sufficient",
    "reasonable",
    "best",
    "nice",
    "good",
    "tbd",
    "tbc",
    "some",
    "several",
    "many",
    "various",
    "normally",
    "usually",
)
_AMBIG_RE = re.compile(r"(?<![\w-])(" + "|".join(re.escape(t) for t in AMBIGUOUS_TERMS) + r")(?![\w-])", re.I)
_MEASURABLE_RE = re.compile(r"\d")
_WEAK_MODAL_RE = re.compile(r"\b(may|might|could possibly|should ideally)\b", re.I)


def _issue(severity: str, rule: str, message: str, key: str | None = None) -> dict[str, Any]:
    return {"severity": severity, "rule": rule, "requirement": key, "message": message}


def validate(s: Session, project: Project) -> dict[str, Any]:
    reqs = list(
        s.scalars(select(Requirement).where(Requirement.project_id == project.id).order_by(Requirement.key))
    )
    active = [r for r in reqs if r.status != "rejected" and r.priority != "wont"]
    issues: list[dict[str, Any]] = []

    if not active:
        issues.append(_issue("error", "no-requirements", "the project has no active requirements"))

    for r in active:
        text = f"{r.title}. {r.description}"
        if r.priority in ("must", "should") and not r.acceptance_criteria:
            issues.append(
                _issue(
                    "error",
                    "missing-acceptance-criteria",
                    f"{r.priority.upper()} requirement has no acceptance criteria",
                    r.key,
                )
            )
        if r.type == "non_functional":
            measurable = _MEASURABLE_RE.search(text) or any(
                _MEASURABLE_RE.search(c) for c in r.acceptance_criteria
            )
            if not measurable:
                issues.append(
                    _issue(
                        "error",
                        "untestable-nfr",
                        "non-functional requirement has no measurable target (add a number: "
                        "latency, %, uptime, users...)",
                        r.key,
                    )
                )
        found = sorted({m.group(1).lower() for m in _AMBIG_RE.finditer(text)})
        if found:
            issues.append(
                _issue(
                    "warning",
                    "ambiguous-wording",
                    f"ambiguous term(s): {', '.join(found)}; replace with something testable",
                    r.key,
                )
            )
        if _WEAK_MODAL_RE.search(r.title):
            issues.append(_issue("warning", "weak-modal", "title uses a weak modal verb (may/might)", r.key))
        if not r.description.strip():
            issues.append(_issue("warning", "missing-description", "requirement has no description", r.key))
        if len(r.title) > 150:
            issues.append(_issue("warning", "long-title", "title is longer than 150 characters", r.key))
        if r.title.count(" and ") >= 2:
            issues.append(
                _issue(
                    "info",
                    "compound-requirement",
                    "title joins several things with 'and'; consider splitting",
                    r.key,
                )
            )

    norm = [(r.key, re.sub(r"\W+", " ", r.title.lower()).strip()) for r in active]
    for i, (k1, t1) in enumerate(norm):
        for k2, t2 in norm[i + 1 :]:
            if t1 and difflib.SequenceMatcher(None, t1, t2).ratio() >= 0.85:
                issues.append(
                    _issue("warning", "possible-duplicate", f"{k1} and {k2} have very similar titles", k2)
                )

    present = {r.nfr_category for r in active if r.type == "non_functional"}
    for cat in REQUIRED_NFR_CATEGORIES:
        if cat not in present:
            issues.append(
                _issue("error", "missing-nfr-category", f"no non-functional requirement for '{cat}'")
            )

    counts = {sev: sum(1 for i in issues if i["severity"] == sev) for sev in ("error", "warning", "info")}
    return {
        "valid": counts["error"] == 0,
        "counts": counts,
        "requirements_checked": len(active),
        "issues": issues,
    }


# ---- traceability ----------------------------------------------------------


def traceability(s: Session, project: Project) -> dict[str, Any]:
    reqs = list(
        s.scalars(select(Requirement).where(Requirement.project_id == project.id).order_by(Requirement.key))
    )
    stories = list(
        s.scalars(
            select(UserStory)
            .where(UserStory.project_id == project.id)
            .options(selectinload(UserStory.requirements), selectinload(UserStory.tasks))
            .order_by(UserStory.key)
        )
    )
    by_req: dict[str, list[UserStory]] = {r.id: [] for r in reqs}
    for st in stories:
        for r in st.requirements:
            by_req.setdefault(r.id, []).append(st)

    rows = []
    gaps: list[dict[str, Any]] = []
    for r in sorted(reqs, key=lambda x: (PRIORITY_ORDER.get(x.priority, 9), x.key)):
        linked = by_req.get(r.id, [])
        tasks = [t for st in linked for t in st.tasks]
        done = bool(linked) and all(st.status == "done" for st in linked)
        rows.append(
            {
                "requirement": r.key,
                "title": r.title,
                "priority": r.priority,
                "status": r.status,
                "stories": [{"key": st.key, "status": st.status} for st in linked],
                "tasks": [{"key": t.key, "status": t.status} for t in tasks],
                "tests": [],  # filled from TestRun records once the testing toolset lands (Phase 5)
                "releases": [],  # filled from Release records (Phase 7)
                "implemented": done,
            }
        )
        if r.status != "rejected" and r.priority != "wont" and not linked:
            gaps.append({"type": "requirement-without-story", "key": r.key, "priority": r.priority})
    for st in stories:
        if not st.requirements:
            gaps.append({"type": "story-without-requirement", "key": st.key})
    active = [r for r in rows if r["priority"] != "wont" and r["status"] != "rejected"]
    covered = sum(1 for r in active if r["stories"])
    return {
        "coverage": {
            "requirements": len(active),
            "with_stories": covered,
            "percent": round(100 * covered / len(active), 1) if active else 0.0,
        },
        "rows": rows,
        "gaps": gaps,
    }
