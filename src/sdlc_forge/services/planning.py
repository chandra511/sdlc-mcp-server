"""Planning: epics, user stories (with Definition of Ready/Done checks), tasks, sprints, risks."""

from __future__ import annotations

import difflib
import re
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.db.models import Epic, Project, Requirement, Risk, Sprint, Task, UserStory
from sdlc_forge.services.common import (
    FIBONACCI,
    NotFoundError,
    clean_list,
    get_by_key,
    next_key,
    to_dict,
)

# ---- serialization -----------------------------------------------------------


def story_dict(st: UserStory) -> dict[str, Any]:
    d = to_dict(st, exclude=("project_id", "epic_id", "sprint_id"))
    d["epic"] = st.epic.key if st.epic else None
    d["sprint"] = st.sprint.name if st.sprint else None
    d["requirements"] = [r.key for r in st.requirements]
    d["tasks"] = [{"key": t.key, "title": t.title, "status": t.status} for t in st.tasks]
    d["statement"] = f"As a {st.as_a}, I want {st.i_want}, so that {st.so_that}." if st.as_a else None
    return d


def task_dict(t: Task) -> dict[str, Any]:
    d = to_dict(t, exclude=("project_id", "story_id"))
    d["story"] = t.story.key if t.story else None
    return d


def _requirements(s: Session, project: Project, keys: list[str] | None) -> list[Requirement]:
    return [get_by_key(s, Requirement, project, k) for k in (keys or [])]


# ---- epics -------------------------------------------------------------------


def create_epic(s: Session, project: Project, *, title: str, description: str) -> dict[str, Any]:
    if not title.strip():
        raise SDLCError("epic title is required")
    epic = Epic(
        project_id=project.id,
        key=next_key(s, project, "EPIC", 2),
        title=title.strip(),
        description=description,
    )
    s.add(epic)
    s.flush()
    return to_dict(epic)


def list_epics(s: Session, project: Project) -> list[dict[str, Any]]:
    epics = s.scalars(select(Epic).where(Epic.project_id == project.id).order_by(Epic.key)).all()
    out = []
    for e in epics:
        stories = s.scalars(select(UserStory).where(UserStory.epic_id == e.id)).all()
        pts = sum(st.story_points or 0 for st in stories)
        done = sum(st.story_points or 0 for st in stories if st.status == "done")
        d = to_dict(e)
        d.update(
            stories=len(stories),
            points=pts,
            done_points=done,
            progress_percent=round(100 * done / pts, 1) if pts else 0.0,
        )
        out.append(d)
    return out


# ---- stories -----------------------------------------------------------------

_GHERKIN_RE = re.compile(r"^\s*(given|scenario)\b.*\bwhen\b.*\bthen\b", re.I | re.S)


def definition_of_ready(st: UserStory) -> list[str]:
    problems = []
    if not (st.as_a and st.i_want and st.so_that):
        problems.append("story statement incomplete (as_a / i_want / so_that)")
    if not st.acceptance_criteria:
        problems.append("no acceptance criteria")
    elif not all(_GHERKIN_RE.search(c) for c in st.acceptance_criteria):
        problems.append("acceptance criteria must be Given/When/Then")
    if st.story_points is None:
        problems.append("not estimated (story_points)")
    elif st.story_points > 13:
        problems.append(f"{st.story_points} points is too big for one sprint; split the story (max 13)")
    if not st.requirements:
        problems.append("not linked to any requirement")
    return problems


def definition_of_done(st: UserStory) -> list[str]:
    problems = []
    open_tasks = [t.key for t in st.tasks if t.status != "done"]
    if open_tasks:
        problems.append(f"open tasks: {', '.join(open_tasks)}")
    if st.status not in ("in_progress", "in_review"):
        problems.append(f"story is '{st.status}'; it must be worked on before it is done")
    return problems


def create_story(
    s: Session,
    project: Project,
    *,
    title: str,
    as_a: str,
    i_want: str,
    so_that: str,
    acceptance_criteria: list[str] | None,
    story_points: int | None,
    priority: str,
    epic: str | None,
    requirement_keys: list[str] | None,
) -> dict[str, Any]:
    if not title.strip():
        raise SDLCError("story title is required")
    if story_points is not None and story_points not in FIBONACCI:
        raise SDLCError(f"story_points must be one of {FIBONACCI}")
    st = UserStory(
        project_id=project.id,
        key=next_key(s, project, "STORY"),
        title=title.strip(),
        as_a=as_a.strip(),
        i_want=i_want.strip(),
        so_that=so_that.strip(),
        acceptance_criteria=clean_list(acceptance_criteria),
        story_points=story_points,
        priority=priority,
        status="backlog",
    )
    if epic:
        st.epic = get_by_key(s, Epic, project, epic)
    st.requirements = _requirements(s, project, requirement_keys)
    s.add(st)
    s.flush()
    out = story_dict(st)
    out["definition_of_ready_gaps"] = definition_of_ready(st)
    return out


def update_story(
    s: Session, project: Project, key: str, changes: dict[str, Any], *, force: bool, force_reason: str | None
) -> dict[str, Any]:
    st = get_by_key(s, UserStory, project, key)
    allowed = {
        "title",
        "as_a",
        "i_want",
        "so_that",
        "acceptance_criteria",
        "story_points",
        "priority",
        "status",
        "epic",
        "requirement_keys",
        "add_requirement_keys",
    }
    unknown = set(changes) - allowed
    if unknown:
        raise SDLCError(f"cannot update field(s): {', '.join(sorted(unknown))}")
    new_status = changes.pop("status", None)
    if (
        "story_points" in changes
        and changes["story_points"] is not None
        and changes["story_points"] not in FIBONACCI
    ):
        raise SDLCError(f"story_points must be one of {FIBONACCI}")
    if "acceptance_criteria" in changes:
        changes["acceptance_criteria"] = clean_list(changes["acceptance_criteria"])
    if "epic" in changes:
        e = changes.pop("epic")
        st.epic = get_by_key(s, Epic, project, e) if e else None
    if "requirement_keys" in changes:
        st.requirements = _requirements(s, project, changes.pop("requirement_keys"))
    if "add_requirement_keys" in changes:
        existing = {r.id for r in st.requirements}
        for r in _requirements(s, project, changes.pop("add_requirement_keys")):
            if r.id not in existing:
                st.requirements.append(r)
    for k, v in changes.items():
        setattr(st, k, v)
    s.flush()

    warnings: list[str] = []
    if new_status and new_status != st.status:
        problems: list[str] = []
        if new_status == "ready":
            problems = definition_of_ready(st)
        elif new_status in ("in_progress", "in_review") and st.status == "backlog":
            problems = ["story must pass the Definition of Ready (status 'ready') before work starts"]
        elif new_status == "done":
            problems = definition_of_done(st)
        if problems:
            if not force:
                raise SDLCError(
                    f"{st.key} cannot move to '{new_status}': "
                    + "; ".join(problems)
                    + ". Fix these, or pass force=true with force_reason."
                )
            if not force_reason:
                raise SDLCError("force=true needs a force_reason (it is recorded in the audit log)")
            warnings = [f"forced past: {p}" for p in problems]
        st.status = new_status
        s.flush()
    out = story_dict(st)
    if warnings:
        out["warnings"] = warnings
    if new_status == "done":
        out["note"] = (
            "Definition of Done checks for tests, coverage and scans are added with the testing "
            "and security toolsets (Phase 5)."
        )
    return out


def get_story(s: Session, project: Project, key: str) -> dict[str, Any]:
    st = get_by_key(s, UserStory, project, key)
    out = story_dict(st)
    out["definition_of_ready_gaps"] = definition_of_ready(st)
    return out


def list_stories(
    s: Session,
    project: Project,
    *,
    status: str | None,
    epic: str | None,
    sprint: str | None,
    unplanned_only: bool,
) -> list[dict[str, Any]]:
    stmt = (
        select(UserStory)
        .where(UserStory.project_id == project.id)
        .options(selectinload(UserStory.requirements), selectinload(UserStory.tasks))
        .order_by(UserStory.key)
    )
    if status:
        stmt = stmt.where(UserStory.status == status)
    if epic:
        stmt = stmt.where(UserStory.epic_id == get_by_key(s, Epic, project, epic).id)
    if sprint:
        stmt = stmt.where(UserStory.sprint_id == _sprint(s, project, sprint).id)
    if unplanned_only:
        stmt = stmt.where(UserStory.sprint_id.is_(None))
    return [story_dict(st) for st in s.scalars(stmt)]


# ---- tasks -------------------------------------------------------------------


def create_task(
    s: Session,
    project: Project,
    *,
    title: str,
    description: str,
    type_: str,
    story: str | None,
    assignee: str | None,
    estimate_hours: float | None,
) -> dict[str, Any]:
    if not title.strip():
        raise SDLCError("task title is required")
    t = Task(
        project_id=project.id,
        key=next_key(s, project, "TASK"),
        title=title.strip(),
        description=description,
        type=type_,
        status="todo",
        assignee=assignee,
        estimate_hours=estimate_hours,
    )
    if story:
        t.story = get_by_key(s, UserStory, project, story)
    s.add(t)
    s.flush()
    return task_dict(t)


def update_task(s: Session, project: Project, key: str, changes: dict[str, Any]) -> dict[str, Any]:
    t = get_by_key(s, Task, project, key)
    allowed = {"title", "description", "type", "status", "assignee", "estimate_hours", "branch", "story"}
    unknown = set(changes) - allowed
    if unknown:
        raise SDLCError(f"cannot update field(s): {', '.join(sorted(unknown))}")
    if "story" in changes:
        k = changes.pop("story")
        t.story = get_by_key(s, UserStory, project, k) if k else None
    for k, v in changes.items():
        setattr(t, k, v)
    # Starting a task starts its story, if the story is ready.
    if t.status in ("in_progress", "in_review") and t.story and t.story.status == "ready":
        t.story.status = "in_progress"
    s.flush()
    return task_dict(t)


def task_board(s: Session, project: Project, *, assignee: str | None, story: str | None) -> dict[str, Any]:
    stmt = select(Task).where(Task.project_id == project.id).order_by(Task.key)
    if assignee:
        stmt = stmt.where(Task.assignee == assignee)
    if story:
        stmt = stmt.where(Task.story_id == get_by_key(s, UserStory, project, story).id)
    columns: dict[str, list[dict[str, Any]]] = {
        c: [] for c in ("todo", "in_progress", "in_review", "blocked", "done")
    }
    for t in s.scalars(stmt):
        columns.setdefault(t.status, []).append(task_dict(t))
    return {"columns": columns, "counts": {k: len(v) for k, v in columns.items()}}


# ---- sprints -----------------------------------------------------------------


def _sprint(s: Session, project: Project, name: str) -> Sprint:
    sp = s.scalar(select(Sprint).where(Sprint.project_id == project.id, Sprint.name == name))
    if sp is None:
        raise NotFoundError(f"sprint {name!r} not found in project {project.slug}")
    return sp


def sprint_dict(s: Session, sp: Sprint) -> dict[str, Any]:
    d = to_dict(sp)
    stories = s.scalars(select(UserStory).where(UserStory.sprint_id == sp.id).order_by(UserStory.key)).all()
    d["stories"] = [
        {"key": st.key, "title": st.title, "points": st.story_points, "status": st.status} for st in stories
    ]
    d["committed_points"] = (
        sp.committed_at_close
        if sp.committed_at_close is not None
        else sum(st.story_points or 0 for st in stories)
    )
    d["done_points"] = sum(st.story_points or 0 for st in stories if st.status == "done")
    return d


def create_sprint(
    s: Session, project: Project, *, name: str, goal: str, start: date, end: date, capacity_points: int
) -> dict[str, Any]:
    if end <= start:
        raise SDLCError("end_date must be after start_date")
    if capacity_points <= 0:
        raise SDLCError("capacity_points must be positive")
    if s.scalar(select(Sprint).where(Sprint.project_id == project.id, Sprint.name == name)):
        raise SDLCError(f"sprint {name!r} already exists")
    overlapping = s.scalars(
        select(Sprint).where(
            Sprint.project_id == project.id,
            Sprint.status != "closed",
            Sprint.start_date < end,
            Sprint.end_date > start,
        )
    ).all()
    sp = Sprint(
        project_id=project.id,
        name=name,
        goal=goal,
        start_date=start,
        end_date=end,
        capacity_points=capacity_points,
        status="planned",
    )
    s.add(sp)
    s.flush()
    out = sprint_dict(s, sp)
    if overlapping:
        out["warnings"] = [f"overlaps open sprint(s): {', '.join(o.name for o in overlapping)}"]
    return out


def plan_sprint(
    s: Session,
    project: Project,
    *,
    sprint: str,
    story_keys: list[str],
    allow_over_capacity: bool,
    allow_not_ready: bool,
) -> dict[str, Any]:
    sp = _sprint(s, project, sprint)
    if sp.status == "closed":
        raise SDLCError(f"sprint {sprint!r} is closed")
    stories = [get_by_key(s, UserStory, project, k) for k in story_keys]
    problems = []
    for st in stories:
        if st.sprint_id and st.sprint_id != sp.id and st.sprint and st.sprint.status != "closed":
            problems.append(f"{st.key} is already in sprint {st.sprint.name!r}")
        if st.status == "done":
            problems.append(f"{st.key} is already done")
        if st.status == "backlog" and not allow_not_ready:
            gaps = definition_of_ready(st)
            problems.append(f"{st.key} is not ready ({'; '.join(gaps) or 'mark it ready first'})")
    if problems:
        raise SDLCError("cannot plan sprint: " + " | ".join(problems))
    current = s.scalars(select(UserStory).where(UserStory.sprint_id == sp.id)).all()
    ids = {st.id for st in current}
    total = sum(st.story_points or 0 for st in current) + sum(
        st.story_points or 0 for st in stories if st.id not in ids
    )
    if total > sp.capacity_points and not allow_over_capacity:
        raise SDLCError(
            f"{total} points exceeds capacity {sp.capacity_points}; drop stories or pass "
            "allow_over_capacity=true"
        )
    for st in stories:
        st.sprint = sp
    s.flush()
    out = sprint_dict(s, sp)
    out["utilization_percent"] = round(100 * out["committed_points"] / sp.capacity_points, 1)
    return out


def start_sprint(s: Session, project: Project, sprint: str) -> dict[str, Any]:
    sp = _sprint(s, project, sprint)
    if sp.status != "planned":
        raise SDLCError(f"sprint {sprint!r} is {sp.status}, not planned")
    active = s.scalar(select(Sprint).where(Sprint.project_id == project.id, Sprint.status == "active"))
    if active:
        raise SDLCError(f"sprint {active.name!r} is still active; close it first")
    if not s.scalars(select(UserStory).where(UserStory.sprint_id == sp.id)).first():
        raise SDLCError("cannot start an empty sprint; plan stories into it first")
    sp.status = "active"
    s.flush()
    return sprint_dict(s, sp)


def close_sprint(s: Session, project: Project, sprint: str, carry_over_to: str | None) -> dict[str, Any]:
    sp = _sprint(s, project, sprint)
    if sp.status != "active":
        raise SDLCError(f"sprint {sprint!r} is {sp.status}; only an active sprint can be closed")
    target = _sprint(s, project, carry_over_to) if carry_over_to else None
    if target is not None and target.status == "closed":
        raise SDLCError(f"cannot carry over into closed sprint {carry_over_to!r}")
    stories = s.scalars(select(UserStory).where(UserStory.sprint_id == sp.id)).all()
    done = [st for st in stories if st.status == "done"]
    unfinished = [st for st in stories if st.status != "done"]
    sp.velocity = sum(st.story_points or 0 for st in done)
    sp.committed_at_close = sum(st.story_points or 0 for st in stories)
    sp.status = "closed"
    for st in unfinished:
        st.sprint = target
    s.flush()
    out = sprint_dict(s, sp)
    out["velocity"] = sp.velocity
    out["carried_over"] = [st.key for st in unfinished]
    out["carried_to"] = target.name if target else "backlog"
    # The closed sprint keeps only finished stories; list what was committed for the record.
    out["average_velocity"] = average_velocity(s, project)
    return out


def average_velocity(s: Session, project: Project, last: int = 3) -> float | None:
    vel = s.scalars(
        select(Sprint.velocity)
        .where(Sprint.project_id == project.id, Sprint.status == "closed", Sprint.velocity.is_not(None))
        .order_by(Sprint.end_date.desc())
        .limit(last)
    ).all()
    values = [v for v in vel if v is not None]
    return round(sum(values) / len(values), 1) if values else None


def list_sprints(s: Session, project: Project) -> list[dict[str, Any]]:
    return [
        sprint_dict(s, sp)
        for sp in s.scalars(select(Sprint).where(Sprint.project_id == project.id).order_by(Sprint.start_date))
    ]


# ---- estimation ----------------------------------------------------------------

_COMPLEXITY_WORDS = {
    "integrat": 2,
    "payment": 3,
    "migrat": 2,
    "auth": 2,
    "security": 2,
    "real-time": 3,
    "realtime": 3,
    "report": 1,
    "export": 1,
    "import": 2,
    "notification": 1,
    "email": 1,
    "search": 2,
    "upload": 1,
    "permission": 2,
    "role": 1,
    "sync": 2,
    "offline": 3,
    "third-party": 2,
    "api": 1,
    "dashboard": 2,
}


def estimate_assist(s: Session, project: Project, key: str) -> dict[str, Any]:
    st = get_by_key(s, UserStory, project, key)
    text = f"{st.title} {st.i_want} {' '.join(st.acceptance_criteria)}".lower()
    signals: list[str] = []
    score = 1.0 + 0.75 * max(len(st.acceptance_criteria) - 1, 0)
    signals.append(f"{len(st.acceptance_criteria)} acceptance criteria")
    for word, weight in _COMPLEXITY_WORDS.items():
        if word in text:
            score += weight
            signals.append(f"mentions '{word}' (+{weight})")
    heuristic = min(FIBONACCI, key=lambda f: abs(f - score))

    others = s.scalars(
        select(UserStory).where(
            UserStory.project_id == project.id, UserStory.id != st.id, UserStory.story_points.is_not(None)
        )
    ).all()
    similar = sorted(
        ((difflib.SequenceMatcher(None, st.title.lower(), o.title.lower()).ratio(), o) for o in others),
        key=lambda x: x[0],
        reverse=True,
    )[:3]
    similar_out = [
        {"key": o.key, "title": o.title, "points": o.story_points, "similarity": round(r, 2)}
        for r, o in similar
        if r >= 0.4
    ]
    suggestion = heuristic
    if similar_out:
        avg = sum(float(x["points"] or 0) for x in similar_out) / len(similar_out)
        suggestion = min(FIBONACCI, key=lambda f: abs(f - (heuristic + avg) / 2))
    return {
        "story": st.key,
        "current_points": st.story_points,
        "suggested_points": suggestion,
        "heuristic_points": heuristic,
        "signals": signals,
        "similar_stories": similar_out,
        "average_velocity": average_velocity(s, project),
        "note": "A heuristic to anchor discussion. The team (or you, with the user) makes the final "
        "estimate.",
    }


# ---- risks ---------------------------------------------------------------------


def _risk_dict(r: Risk) -> dict[str, Any]:
    d = to_dict(r)
    d["score"] = r.probability * r.impact
    d["level"] = "high" if d["score"] >= 15 else "medium" if d["score"] >= 8 else "low"
    return d


def add_risk(
    s: Session,
    project: Project,
    *,
    title: str,
    description: str,
    probability: int,
    impact: int,
    mitigation: str,
    owner: str | None,
    tags: list[str] | None,
) -> dict[str, Any]:
    for name, v in (("probability", probability), ("impact", impact)):
        if not 1 <= v <= 5:
            raise SDLCError(f"{name} must be 1-5")
    r = Risk(
        project_id=project.id,
        key=next_key(s, project, "RISK"),
        title=title.strip(),
        description=description,
        probability=probability,
        impact=impact,
        mitigation=mitigation,
        owner=owner,
        status="open",
        tags=clean_list(tags),
    )
    s.add(r)
    s.flush()
    return _risk_dict(r)


def update_risk(s: Session, project: Project, key: str, changes: dict[str, Any]) -> dict[str, Any]:
    r = get_by_key(s, Risk, project, key)
    allowed = {"title", "description", "probability", "impact", "mitigation", "owner", "status", "tags"}
    unknown = set(changes) - allowed
    if unknown:
        raise SDLCError(f"cannot update field(s): {', '.join(sorted(unknown))}")
    for name in ("probability", "impact"):
        if name in changes and not 1 <= changes[name] <= 5:
            raise SDLCError(f"{name} must be 1-5")
    for k, v in changes.items():
        setattr(r, k, v)
    s.flush()
    return _risk_dict(r)


def list_risks(s: Session, project: Project, *, status: str | None, min_score: int) -> list[dict[str, Any]]:
    stmt = select(Risk).where(Risk.project_id == project.id)
    if status:
        stmt = stmt.where(Risk.status == status)
    risks = [_risk_dict(r) for r in s.scalars(stmt) if r.probability * r.impact >= min_score]
    return sorted(risks, key=lambda d: (-d["score"], d["key"]))
