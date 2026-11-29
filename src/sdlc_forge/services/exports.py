"""Document generation (PRD, SRS, CSV, traceability, roadmap) into the project's ``docs/`` folder."""

from __future__ import annotations

import csv
import io
import math
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.core.templates import render
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import Project, Requirement, UserStory
from sdlc_forge.services import planning, requirements
from sdlc_forge.services.common import PHASES, PRIORITY_ORDER, to_dict


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")


def _requirement_groups(s: Session, project: Project) -> dict[str, list[dict[str, Any]]]:
    reqs = sorted(
        (
            to_dict(r)
            for r in s.scalars(select(Requirement).where(Requirement.project_id == project.id))
            if r.status != "rejected"
        ),
        key=lambda r: (PRIORITY_ORDER.get(r["priority"], 9), r["key"]),
    )
    return {
        "functional": [r for r in reqs if r["type"] == "functional"],
        "non_functional": sorted(
            (r for r in reqs if r["type"] == "non_functional"), key=lambda r: (r["nfr_category"], r["key"])
        ),
        "constraints": [r for r in reqs if r["type"] == "constraint"],
    }


def requirements_csv(s: Session, project: Project) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(
        [
            "key",
            "type",
            "nfr_category",
            "priority",
            "status",
            "title",
            "description",
            "acceptance_criteria",
            "source",
            "stories",
        ]
    )
    reqs = s.scalars(
        select(Requirement).where(Requirement.project_id == project.id).order_by(Requirement.key)
    )
    for r in reqs:
        stories = s.scalars(select(UserStory.key).where(UserStory.requirements.any(id=r.id))).all()
        w.writerow(
            [
                r.key,
                r.type,
                r.nfr_category or "",
                r.priority,
                r.status,
                r.title,
                r.description,
                " | ".join(r.acceptance_criteria),
                r.source or "",
                " ".join(stories),
            ]
        )
    return buf.getvalue()


def render_doc(s: Session, project: Project, kind: str) -> tuple[str, str]:
    """Returns (relative path inside the project, content)."""
    base: dict[str, Any] = {"project": project, "generated_at": _now()}
    if kind == "csv":
        return "docs/requirements.csv", requirements_csv(s, project)
    if kind == "prd":
        ctx = {
            **base,
            **_requirement_groups(s, project),
            "stakeholders": requirements.list_stakeholders(s, project),
            "epics": planning.list_epics(s, project),
            "stories": planning.list_stories(
                s, project, status=None, epic=None, sprint=None, unplanned_only=False
            ),
            "risks": planning.list_risks(s, project, status=None, min_score=0),
            "validation": requirements.validate(s, project),
        }
        return "docs/prd.md", render("docs/prd.md.j2", **ctx)
    if kind == "srs":
        ctx = {
            **base,
            **_requirement_groups(s, project),
            "stakeholders": requirements.list_stakeholders(s, project),
            "trace": requirements.traceability(s, project),
        }
        return "docs/srs.md", render("docs/srs.md.j2", **ctx)
    if kind == "traceability":
        return "docs/traceability.md", render(
            "docs/traceability.md.j2", **base, trace=requirements.traceability(s, project)
        )
    if kind == "roadmap":
        sprints = planning.list_sprints(s, project)
        avg = planning.average_velocity(s, project)
        remaining = sum(
            st.story_points or 0
            for st in s.scalars(
                select(UserStory).where(UserStory.project_id == project.id, UserStory.status != "done")
            )
        )
        forecast = None
        if avg:
            forecast = {
                "remaining_points": remaining,
                "average_velocity": avg,
                "sprints_needed": math.ceil(remaining / avg) if remaining else 0,
            }
        ctx = {
            **base,
            "phases": PHASES,
            "phase_index": PHASES.index(project.phase),
            "sprints": sprints,
            "epics": planning.list_epics(s, project),
            "forecast": forecast,
        }
        return "docs/roadmap.md", render("docs/roadmap.md.j2", **ctx)
    raise ValueError(f"unknown document kind {kind!r}")


def write_doc(
    s: Session, workspace: Workspace, project: Project, kind: str, *, dry_run: bool, include_content: bool
) -> dict[str, Any]:
    rel, content = render_doc(s, project, kind)
    res = workspace.write_text(workspace.project_path(project.slug, rel), content, dry_run=dry_run)
    out: dict[str, Any] = {
        "kind": kind,
        "path": res.path,
        "written": res.written,
        "changed": res.changed,
        "bytes": res.bytes,
    }
    if dry_run:
        out["diff"] = res.diff
    if include_content:
        out["content"] = content
    return out
