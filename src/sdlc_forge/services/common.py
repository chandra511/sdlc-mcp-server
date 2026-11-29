"""Shared vocabulary, lookups and serialization for the lifecycle services."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal, TypeVar

from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.db.base import Base
from sdlc_forge.db.models import KeyCounter, Project

PHASES: tuple[str, ...] = (
    "inception",
    "requirements",
    "design",
    "implementation",
    "testing",
    "staging",
    "release",
    "maintenance",
)

Phase = Literal[
    "inception", "requirements", "design", "implementation", "testing", "staging", "release", "maintenance"
]
Methodology = Literal["scrum", "kanban", "waterfall"]
StakeholderRole = Literal[
    "client",
    "product_owner",
    "sponsor",
    "end_user",
    "developer",
    "qa",
    "ops",
    "security",
    "designer",
    "other",
]
Raci = Literal["R", "A", "C", "I"]
RequirementType = Literal["functional", "non_functional", "constraint"]
NfrCategory = Literal[
    "performance",
    "security",
    "availability",
    "scalability",
    "usability",
    "accessibility",
    "compliance",
    "maintainability",
    "portability",
    "observability",
    "data",
]
Priority = Literal["must", "should", "could", "wont"]
RequirementStatus = Literal["draft", "approved", "implemented", "verified", "rejected"]
StoryStatus = Literal["backlog", "ready", "in_progress", "in_review", "done"]
TaskType = Literal["feature", "bug", "chore", "spike"]
TaskStatus = Literal["todo", "in_progress", "in_review", "blocked", "done"]
RiskStatus = Literal["open", "mitigating", "closed", "occurred"]

REQUIRED_NFR_CATEGORIES = ("performance", "security", "availability")
FIBONACCI = (1, 2, 3, 5, 8, 13, 21)
PRIORITY_ORDER = {"must": 0, "should": 1, "could": 2, "wont": 3}

M = TypeVar("M", bound=Base)


class NotFoundError(SDLCError):
    pass


def get_project(s: Session, slug: str, *, allow_archived: bool = False) -> Project:
    project = s.scalar(select(Project).where(Project.slug == slug))
    if project is None:
        known = ", ".join(s.scalars(select(Project.slug).order_by(Project.slug)).all()) or "none"
        raise NotFoundError(f"no project {slug!r} (projects: {known})")
    if project.archived and not allow_archived:
        raise SDLCError(f"project {slug!r} is archived; unarchive it with project_archive(archived=false)")
    return project


def get_by_key(s: Session, model: type[M], project: Project, key: str) -> M:
    key = key.strip().upper()
    stmt: Any = select(model).where(
        model.project_id == project.id,  # type: ignore[attr-defined]
        model.key == key,  # type: ignore[attr-defined]
    )
    obj: M | None = s.scalar(stmt)
    if obj is None:
        raise NotFoundError(f"{model.__name__} {key} not found in project {project.slug}")
    return obj


def next_key(s: Session, project: Project, prefix: str, width: int = 3) -> str:
    counter = s.get(KeyCounter, (project.id, prefix))
    if counter is None:
        counter = KeyCounter(project_id=project.id, prefix=prefix, value=0)
        s.add(counter)
    counter.value += 1
    s.flush()
    return f"{prefix}-{counter.value:0{width}d}"


def to_dict(obj: Base, *, exclude: tuple[str, ...] = ("project_id",)) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for col in obj.__table__.columns:  # type: ignore[attr-defined]
        if col.key in exclude:
            continue
        v = getattr(obj, col.key)
        if isinstance(v, datetime | date):
            v = v.isoformat()
        out[col.key] = v
    return out


def clean_list(items: list[str] | None) -> list[str]:
    return [i.strip() for i in (items or []) if i and i.strip()]
