"""Planning toolset: epics, stories, tasks, sprints, estimation, risks, roadmap."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Any

from sdlc_forge.services import exports
from sdlc_forge.services import planning as svc
from sdlc_forge.services.common import (
    Priority,
    RiskStatus,
    StoryStatus,
    TaskStatus,
    TaskType,
    get_project,
)

if TYPE_CHECKING:
    from sdlc_forge.app import App


def _given(**kwargs: Any) -> dict[str, Any]:
    return {k: v for k, v in kwargs.items() if v is not None}


def register(app: App) -> None:
    ts = app.toolsets

    # ---- epics ---------------------------------------------------------------
    @ts.tool("planning", title="Create an epic")
    def epic_create(project: str, title: str, description: str = "") -> dict[str, Any]:
        """Create an epic (a large body of work that groups stories). Gets a key like EPIC-01."""
        with app.db.session() as s:
            return svc.create_epic(s, get_project(s, project), title=title, description=description)

    @ts.tool("planning", title="List epics", read_only=True, idempotent=True)
    def epic_list(project: str) -> list[dict[str, Any]]:
        """Epics with story counts and points progress."""
        with app.db.session() as s:
            return svc.list_epics(s, get_project(s, project, allow_archived=True))

    # ---- stories -------------------------------------------------------------
    @ts.tool("planning", title="Create a user story")
    def story_create(
        project: str,
        title: str,
        as_a: str,
        i_want: str,
        so_that: str,
        acceptance_criteria: list[str] | None = None,
        story_points: int | None = None,
        priority: Priority = "should",
        epic: str | None = None,
        requirement_keys: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create a user story ("As a <as_a>, I want <i_want>, so that <so_that>") in the backlog.
        Acceptance criteria must be Gherkin: "Given ... When ... Then ...". Points use Fibonacci
        (1,2,3,5,8,13,21). Link the requirements it implements with requirement_keys (REQ-001...).
        The result lists what is still missing for the Definition of Ready."""
        with app.db.session() as s:
            return svc.create_story(
                s,
                get_project(s, project),
                title=title,
                as_a=as_a,
                i_want=i_want,
                so_that=so_that,
                acceptance_criteria=acceptance_criteria,
                story_points=story_points,
                priority=priority,
                epic=epic,
                requirement_keys=requirement_keys,
            )

    @ts.tool("planning", title="Update a user story")
    def story_update(
        project: str,
        key: str,
        status: StoryStatus | None = None,
        title: str | None = None,
        as_a: str | None = None,
        i_want: str | None = None,
        so_that: str | None = None,
        acceptance_criteria: list[str] | None = None,
        story_points: int | None = None,
        priority: Priority | None = None,
        epic: str | None = None,
        requirement_keys: list[str] | None = None,
        add_requirement_keys: list[str] | None = None,
        force: bool = False,
        force_reason: str | None = None,
    ) -> dict[str, Any]:
        """Change a story. Status changes are checked: 'ready' needs the Definition of Ready (full statement,
        Gherkin criteria, estimate <= 13, linked requirement); work can't start from 'backlog'; 'done' needs
        all tasks done. `force` with a `force_reason` bypasses a check (recorded in the audit log)."""
        changes = _given(
            title=title,
            as_a=as_a,
            i_want=i_want,
            so_that=so_that,
            acceptance_criteria=acceptance_criteria,
            story_points=story_points,
            priority=priority,
            epic=epic,
            requirement_keys=requirement_keys,
            add_requirement_keys=add_requirement_keys,
            status=status,
        )
        with app.db.session() as s:
            return svc.update_story(
                s, get_project(s, project), key, changes, force=force, force_reason=force_reason
            )

    @ts.tool("planning", title="Get a user story", read_only=True, idempotent=True)
    def story_get(project: str, key: str) -> dict[str, Any]:
        """One story with its tasks, linked requirements and Definition of Ready gaps."""
        with app.db.session() as s:
            return svc.get_story(s, get_project(s, project, allow_archived=True), key)

    @ts.tool("planning", title="List user stories (backlog)", read_only=True, idempotent=True)
    def story_list(
        project: str,
        status: StoryStatus | None = None,
        epic: str | None = None,
        sprint: str | None = None,
        unplanned_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Stories filtered by status, epic or sprint name. unplanned_only lists the backlog not yet in a
        sprint."""
        with app.db.session() as s:
            return svc.list_stories(
                s,
                get_project(s, project, allow_archived=True),
                status=status,
                epic=epic,
                sprint=sprint,
                unplanned_only=unplanned_only,
            )

    @ts.tool("planning", title="Suggest a story estimate", read_only=True, idempotent=True)
    def estimate_assist(project: str, key: str) -> dict[str, Any]:
        """Heuristic story-point suggestion from acceptance criteria, complexity keywords and similar
        estimated stories, plus the team's average velocity. Use it to anchor an estimate, not as the
        answer."""
        with app.db.session() as s:
            return svc.estimate_assist(s, get_project(s, project, allow_archived=True), key)

    # ---- tasks ---------------------------------------------------------------
    @ts.tool("planning", title="Create a task")
    def task_create(
        project: str,
        title: str,
        story: str | None = None,
        type: TaskType = "feature",
        description: str = "",
        assignee: str | None = None,
        estimate_hours: float | None = None,
    ) -> dict[str, Any]:
        """Create a task (TASK-001...), usually under a story."""
        with app.db.session() as s:
            return svc.create_task(
                s,
                get_project(s, project),
                title=title,
                description=description,
                type_=type,
                story=story,
                assignee=assignee,
                estimate_hours=estimate_hours,
            )

    @ts.tool("planning", title="Update a task", idempotent=True)
    def task_update(
        project: str,
        key: str,
        status: TaskStatus | None = None,
        title: str | None = None,
        description: str | None = None,
        type: TaskType | None = None,
        assignee: str | None = None,
        estimate_hours: float | None = None,
        branch: str | None = None,
        story: str | None = None,
    ) -> dict[str, Any]:
        """Change a task. Moving a task to in_progress also starts its story if the story is 'ready'."""
        changes = _given(
            status=status,
            title=title,
            description=description,
            type=type,
            assignee=assignee,
            estimate_hours=estimate_hours,
            branch=branch,
            story=story,
        )
        with app.db.session() as s:
            return svc.update_task(s, get_project(s, project), key, changes)

    @ts.tool("planning", title="Task board", read_only=True, idempotent=True)
    def task_list(project: str, assignee: str | None = None, story: str | None = None) -> dict[str, Any]:
        """Kanban board of tasks by column (todo, in_progress, in_review, blocked, done)."""
        with app.db.session() as s:
            return svc.task_board(
                s, get_project(s, project, allow_archived=True), assignee=assignee, story=story
            )

    # ---- sprints -------------------------------------------------------------
    @ts.tool("planning", title="Create a sprint")
    def sprint_create(
        project: str, name: str, start_date: date, end_date: date, capacity_points: int, goal: str = ""
    ) -> dict[str, Any]:
        """Create a planned sprint with dates (YYYY-MM-DD) and a capacity in story points."""
        with app.db.session() as s:
            return svc.create_sprint(
                s,
                get_project(s, project),
                name=name,
                goal=goal,
                start=start_date,
                end=end_date,
                capacity_points=capacity_points,
            )

    @ts.tool("planning", title="Plan stories into a sprint")
    def sprint_plan(
        project: str,
        sprint: str,
        story_keys: list[str],
        allow_over_capacity: bool = False,
        allow_not_ready: bool = False,
    ) -> dict[str, Any]:
        """Add stories to a sprint. Stories must be 'ready' (Definition of Ready) and the total must fit the
        sprint capacity, unless explicitly allowed."""
        with app.db.session() as s:
            return svc.plan_sprint(
                s,
                get_project(s, project),
                sprint=sprint,
                story_keys=story_keys,
                allow_over_capacity=allow_over_capacity,
                allow_not_ready=allow_not_ready,
            )

    @ts.tool("planning", title="Start a sprint")
    def sprint_start(project: str, sprint: str) -> dict[str, Any]:
        """Start a planned sprint. Only one sprint can be active."""
        with app.db.session() as s:
            return svc.start_sprint(s, get_project(s, project), sprint)

    @ts.tool("planning", title="Close a sprint")
    def sprint_close(project: str, sprint: str, carry_over_to: str | None = None) -> dict[str, Any]:
        """Close the active sprint: velocity = points of done stories. Unfinished stories move to
        `carry_over_to` (a sprint name) or back to the backlog."""
        with app.db.session() as s:
            return svc.close_sprint(s, get_project(s, project), sprint, carry_over_to)

    @ts.tool("planning", title="List sprints", read_only=True, idempotent=True)
    def sprint_list(project: str) -> dict[str, Any]:
        """Sprints with committed/done points, plus average velocity of the last three closed sprints."""
        with app.db.session() as s:
            p = get_project(s, project, allow_archived=True)
            return {"sprints": svc.list_sprints(s, p), "average_velocity": svc.average_velocity(s, p)}

    # ---- risks ---------------------------------------------------------------
    @ts.tool("planning", title="Add a risk")
    def risk_add(
        project: str,
        title: str,
        probability: int,
        impact: int,
        description: str = "",
        mitigation: str = "",
        owner: str | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Add a risk to the register. probability and impact are 1-5; score = probability x impact
        (15+ is high)."""
        with app.db.session() as s:
            return svc.add_risk(
                s,
                get_project(s, project),
                title=title,
                description=description,
                probability=probability,
                impact=impact,
                mitigation=mitigation,
                owner=owner,
                tags=tags,
            )

    @ts.tool("planning", title="Update a risk", idempotent=True)
    def risk_update(
        project: str,
        key: str,
        status: RiskStatus | None = None,
        probability: int | None = None,
        impact: int | None = None,
        mitigation: str | None = None,
        owner: str | None = None,
        title: str | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Change a risk's assessment, mitigation, owner or status."""
        changes = _given(
            status=status,
            probability=probability,
            impact=impact,
            mitigation=mitigation,
            owner=owner,
            title=title,
            description=description,
            tags=tags,
        )
        with app.db.session() as s:
            return svc.update_risk(s, get_project(s, project), key, changes)

    @ts.tool("planning", title="Risk register", read_only=True, idempotent=True)
    def risk_list(project: str, status: RiskStatus | None = None, min_score: int = 0) -> list[dict[str, Any]]:
        """Risks sorted by score, highest first."""
        with app.db.session() as s:
            return svc.list_risks(
                s, get_project(s, project, allow_archived=True), status=status, min_score=min_score
            )

    # ---- roadmap -------------------------------------------------------------
    @ts.tool("planning", title="Generate the roadmap")
    def roadmap_generate(project: str, dry_run: bool = False, include_content: bool = True) -> dict[str, Any]:
        """Write docs/roadmap.md: lifecycle position, a Mermaid gantt of sprints, epic progress and a
        velocity-based forecast of remaining sprints."""
        with app.db.session() as s:
            return exports.write_doc(
                s,
                app.workspace,
                get_project(s, project),
                "roadmap",
                dry_run=dry_run,
                include_content=include_content,
            )
