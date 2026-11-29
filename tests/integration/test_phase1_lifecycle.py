"""Phase 1 acceptance: inception -> requirements -> design, backlog and sprint, all through MCP."""

from __future__ import annotations

from typing import Any

from mcp import Client
from sqlalchemy import select

from sdlc_forge.app import App
from sdlc_forge.db.models import GateEvaluation

GHERKIN = "Given a signed-in user When they {act} Then {outcome}"


async def call(c: Client, tool: str, **args: Any) -> Any:
    res = await c.call_tool(tool, args)
    assert not res.is_error, f"{tool} failed: {res.content[0].text if res.content else res}"
    sc = res.structured_content
    return sc["result"] if isinstance(sc, dict) and set(sc) == {"result"} else sc


async def fails(c: Client, tool: str, **args: Any) -> str:
    res = await c.call_tool(tool, args)
    assert res.is_error, f"{tool} unexpectedly succeeded: {res.structured_content}"
    return res.content[0].text


def failing(gate: dict[str, Any]) -> set[str]:
    return {r["rule"] for r in gate["results"] if not r["passed"]}


async def _add_good_requirements(c: Client, slug: str) -> dict[str, str]:
    keys = {}
    keys["login"] = (
        await call(
            c,
            "requirement_add",
            project=slug,
            title="Users sign in with email and password",
            priority="must",
            description="Registered users authenticate to reach their task lists.",
            acceptance_criteria=[
                "A user with valid credentials reaches the dashboard",
                "Five failed attempts lock the account for 15 minutes",
            ],
        )
    )["key"]
    keys["tasks"] = (
        await call(
            c,
            "requirement_add",
            project=slug,
            title="Users create tasks with a title and due date",
            priority="must",
            description="A task has a title (required, max 200 chars) and an optional due date.",
            acceptance_criteria=["A created task appears at the top of the list"],
        )
    )["key"]
    keys["perf"] = (
        await call(
            c,
            "requirement_add",
            project=slug,
            type="non_functional",
            nfr_category="performance",
            title="API responds within 300 ms at p95 for 200 concurrent users",
            priority="must",
            description="Measured on staging with k6.",
            acceptance_criteria=["k6 run shows p95 < 300 ms"],
        )
    )["key"]
    keys["sec"] = (
        await call(
            c,
            "requirement_add",
            project=slug,
            type="non_functional",
            nfr_category="security",
            title="Passwords are hashed with argon2id and OWASP ASVS level 1 controls are met",
            priority="must",
            description="No plain-text secrets at rest.",
            acceptance_criteria=["ASVS L1 checklist has 0 open items"],
        )
    )["key"]
    keys["avail"] = (
        await call(
            c,
            "requirement_add",
            project=slug,
            type="non_functional",
            nfr_category="availability",
            title="Service availability of 99.5% per month",
            priority="should",
            description="Excluding announced maintenance.",
            acceptance_criteria=["Uptime monitor reports >= 99.5%"],
        )
    )["key"]
    return keys


async def test_full_phase1_flow(app: App) -> None:
    async with Client(app.server) as c:
        # ---- inception -------------------------------------------------------
        created = await call(
            c, "project_create", name="Task Tracker", description="Team task tracking.", vision="Tasks."
        )
        slug = created["slug"]
        assert slug == "task-tracker" and created["phase"] == "inception"
        root = app.workspace.project_dir(slug)
        for f in ("sdlc.yaml", "README.md", ".gitignore", "CHANGELOG.md", "docs/README.md"):
            assert (root / f).is_file(), f
        assert [e["name"] for e in created["environments"]] == ["dev", "staging", "prod"]
        assert created["environments"][2]["protected"] is True
        if app.runner.which("git"):
            assert created["git"]["initialized"] and (root / ".git").is_dir()

        assert "already exists" in await fails(c, "project_create", name="Task Tracker")

        res = await call(c, "lifecycle_advance", project=slug, to_phase="requirements")
        assert res["advanced"] is False and res["phase"] == "inception"
        assert failing(res) == {
            "vision-defined",
            "stakeholder-identified",
            "decision-maker",
            "accountable-owner",
        }

        await call(
            c,
            "project_update",
            project=slug,
            vision="Small teams plan, assign and track their work in one place, cutting missed deadlines.",
        )
        await call(c, "stakeholder_add", project=slug, name="Dana (client)", role="client", raci="A")
        await call(c, "stakeholder_add", project=slug, name="Lee", role="developer", raci="R")
        res = await call(c, "lifecycle_advance", project=slug, to_phase="requirements")
        assert res["advanced"] is True and res["phase"] == "requirements"

        # ---- requirements ----------------------------------------------------
        bad = await call(
            c, "requirement_add", project=slug, title="The app is fast and user-friendly", priority="must"
        )
        vague_nfr = await call(
            c,
            "requirement_add",
            project=slug,
            type="non_functional",
            nfr_category="scalability",
            title="The system scales well",
            priority="should",
        )
        assert "nfr_category" in await fails(
            c, "requirement_add", project=slug, type="non_functional", title="No category"
        )

        report = await call(c, "requirement_validate", project=slug)
        rules = {(i["rule"], i["requirement"]) for i in report["issues"]}
        assert not report["valid"]
        assert ("missing-acceptance-criteria", bad["key"]) in rules
        assert ("ambiguous-wording", bad["key"]) in rules
        assert ("untestable-nfr", vague_nfr["key"]) in rules
        assert {r for r, k in rules if r == "missing-nfr-category"} == {"missing-nfr-category"}

        gate = await call(c, "lifecycle_gates", project=slug)
        assert gate["current_phase"] == "requirements"
        assert {"must-have-acceptance-criteria", "nfr-coverage", "requirements-valid"} <= failing(
            gate["next_gate"]
        )

        keys = await _add_good_requirements(c, slug)
        # Fix or drop the bad ones.
        await call(c, "requirement_update", project=slug, key=bad["key"], status="rejected")
        await call(
            c,
            "requirement_update",
            project=slug,
            key=vague_nfr["key"],
            title="The system supports 1,000 registered teams",
            acceptance_criteria=["Load test passes"],
        )
        assert "acceptance criteria" in await fails(
            c,
            "requirement_update",
            project=slug,
            key=keys["login"],
            acceptance_criteria=[],
            status="approved",
        )

        res = await call(c, "lifecycle_advance", project=slug, to_phase="design")
        assert res["advanced"] is False and failing(res) == {"must-approved"}
        must = [
            r["key"] for r in await call(c, "requirement_list", project=slug, priority="must", status="draft")
        ]
        await call(c, "requirements_approve", project=slug, keys=must)
        assert (await call(c, "requirement_validate", project=slug))["valid"]

        assert "skipped" in await fails(c, "lifecycle_advance", project=slug, to_phase="implementation")
        res = await call(c, "lifecycle_advance", project=slug, to_phase="design")
        assert res["advanced"] is True

        # ---- backlog ---------------------------------------------------------
        epic = await call(c, "epic_create", project=slug, title="Task management")
        assert epic["key"] == "EPIC-01"
        story = await call(
            c,
            "story_create",
            project=slug,
            title="Create a task",
            as_a="team member",
            i_want="to create a task with a title and due date",
            so_that="I don't forget work",
            acceptance_criteria=["A task with a title is saved"],
            epic=epic["key"],
        )
        assert set(story["definition_of_ready_gaps"]) >= {
            "not estimated (story_points)",
            "acceptance criteria must be Given/When/Then",
            "not linked to any requirement",
        }
        msg = await fails(c, "story_update", project=slug, key=story["key"], status="ready")
        assert "Definition" not in msg and "cannot move to 'ready'" in msg
        assert "story_points" in await fails(
            c, "story_update", project=slug, key=story["key"], story_points=4
        )

        est = await call(c, "estimate_assist", project=slug, key=story["key"])
        assert est["suggested_points"] in (1, 2, 3, 5, 8, 13, 21)

        ready = await call(
            c,
            "story_update",
            project=slug,
            key=story["key"],
            story_points=3,
            acceptance_criteria=[
                GHERKIN.format(act="submit a title", outcome="the task is listed first"),
                GHERKIN.format(act="submit no title", outcome="they see 'Title is required'"),
            ],
            requirement_keys=[keys["tasks"]],
            status="ready",
        )
        assert ready["status"] == "ready" and ready["requirements"] == [keys["tasks"]]

        login = await call(
            c,
            "story_create",
            project=slug,
            title="Sign in",
            as_a="registered user",
            i_want="to sign in",
            so_that="I can see my tasks",
            story_points=5,
            epic=epic["key"],
            requirement_keys=[keys["login"]],
            acceptance_criteria=[
                GHERKIN.format(act="enter valid credentials", outcome="the dashboard shows")
            ],
        )
        big = await call(
            c,
            "story_create",
            project=slug,
            title="Reporting",
            as_a="manager",
            i_want="reports",
            so_that="I see progress",
            story_points=13,
            acceptance_criteria=[GHERKIN.format(act="open reports", outcome="charts show")],
            requirement_keys=[keys["tasks"]],
        )
        assert login["definition_of_ready_gaps"] == []
        await call(c, "story_update", project=slug, key=login["key"], status="ready")
        await call(c, "story_update", project=slug, key=big["key"], status="ready")

        # Forcing needs a reason.
        loose = await call(
            c, "story_create", project=slug, title="Spike", as_a="dev", i_want="x", so_that="y"
        )
        assert "force_reason" in await fails(
            c, "story_update", project=slug, key=loose["key"], status="ready", force=True
        )
        forced = await call(
            c,
            "story_update",
            project=slug,
            key=loose["key"],
            status="ready",
            force=True,
            force_reason="Time-boxed spike agreed with the client",
        )
        assert forced["warnings"]

        # ---- sprint ----------------------------------------------------------
        await call(
            c,
            "sprint_create",
            project=slug,
            name="Sprint 1",
            start_date="2026-12-01",
            end_date="2026-12-14",
            capacity_points=10,
            goal="Users can sign in and create tasks",
        )
        assert "exceeds capacity" in await fails(
            c,
            "sprint_plan",
            project=slug,
            sprint="Sprint 1",
            story_keys=[story["key"], login["key"], big["key"]],
        )
        assert "empty sprint" in await fails(c, "sprint_start", project=slug, sprint="Sprint 1")
        planned = await call(
            c, "sprint_plan", project=slug, sprint="Sprint 1", story_keys=[story["key"], login["key"]]
        )
        assert planned["committed_points"] == 8 and planned["utilization_percent"] == 80.0
        await call(c, "sprint_start", project=slug, sprint="Sprint 1")

        t1 = await call(c, "task_create", project=slug, title="POST /tasks endpoint", story=story["key"])
        t2 = await call(c, "task_create", project=slug, title="Task form", story=story["key"])
        await call(c, "task_update", project=slug, key=t1["key"], status="in_progress", assignee="Lee")
        assert (await call(c, "story_get", project=slug, key=story["key"]))["status"] == "in_progress"
        await call(c, "task_update", project=slug, key=t1["key"], status="done")
        assert "open tasks" in await fails(c, "story_update", project=slug, key=story["key"], status="done")
        await call(c, "task_update", project=slug, key=t2["key"], status="done")
        await call(c, "story_update", project=slug, key=story["key"], status="done")
        board = await call(c, "task_list", project=slug)
        assert board["counts"]["done"] == 2

        await call(
            c,
            "sprint_create",
            project=slug,
            name="Sprint 2",
            start_date="2026-12-15",
            end_date="2026-12-28",
            capacity_points=10,
        )
        closed = await call(c, "sprint_close", project=slug, sprint="Sprint 1", carry_over_to="Sprint 2")
        assert closed["velocity"] == 3 and closed["carried_over"] == [login["key"]]
        assert closed["average_velocity"] == 3.0
        sprints = await call(c, "sprint_list", project=slug)
        assert [sp["status"] for sp in sprints["sprints"]] == ["closed", "planned"]
        assert sprints["sprints"][0]["committed_points"] == 8  # kept after carry-over

        # ---- risks -----------------------------------------------------------
        assert "1-5" in await fails(c, "risk_add", project=slug, title="x", probability=6, impact=1)
        await call(
            c,
            "risk_add",
            project=slug,
            title="Client changes scope late",
            probability=4,
            impact=4,
            mitigation="Fortnightly demos",
        )
        await call(c, "risk_add", project=slug, title="Hosting cost", probability=2, impact=2)
        risks = await call(c, "risk_list", project=slug)
        assert [r["level"] for r in risks] == ["high", "low"]

        # ---- traceability, status, docs ---------------------------------------
        trace = await call(c, "traceability_matrix", project=slug, write_file=True)
        gap_keys = {g["key"] for g in trace["gaps"] if g["type"] == "requirement-without-story"}
        assert keys["perf"] in gap_keys and keys["tasks"] not in gap_keys
        assert {"type": "story-without-requirement", "key": loose["key"]} in trace["gaps"]
        assert (root / "docs" / "traceability.md").is_file()

        status = await call(c, "project_status", project=slug)
        assert status["project"]["phase"] == "design"
        assert status["counts"]["stories_by_status"]["done"] == 1
        assert status["high_risks"][0]["score"] == 16
        assert status["next_gate"]["ready"] is False

        preview = await call(c, "requirements_export", project=slug, format="prd", dry_run=True)
        assert preview["written"] is False and not (root / "docs" / "prd.md").exists()
        assert "+# Product Requirements Document: Task Tracker" in preview["diff"]
        prd = await call(c, "requirements_export", project=slug, format="prd", include_content=True)
        assert prd["written"] and (root / "docs" / "prd.md").is_file()
        text = prd["content"]
        assert "Dana (client)" in text and keys["login"] in text and "Client changes scope late" in text
        assert "The app is fast" not in text  # rejected requirement left out
        srs = await call(c, "requirements_export", project=slug, format="srs", include_content=True)
        assert (
            "Software Requirements Specification" in srs["content"] and "#### Performance" in srs["content"]
        )
        csv = await call(c, "requirements_export", project=slug, format="csv", include_content=True)
        assert csv["content"].splitlines()[0].startswith("key,type,nfr_category")
        roadmap = await call(c, "roadmap_generate", project=slug)
        assert "gantt" in roadmap["content"] and "Sprint 1" in roadmap["content"]
        assert "more sprint(s)" in roadmap["content"]

        # ---- design -> implementation: not yet automated, needs override -------
        res = await call(c, "lifecycle_advance", project=slug, to_phase="implementation")
        assert res["advanced"] is False and {
            "adr-accepted",
            "data-model-valid",
            "api-designed",
            "threat-model",
        } <= failing(res)
        assert "10 characters" in await fails(
            c, "lifecycle_advance", project=slug, to_phase="implementation", override_reason="ok"
        )
        res = await call(
            c,
            "lifecycle_advance",
            project=slug,
            to_phase="implementation",
            override_reason="Design reviewed manually with the client on 2026-11-29",
        )
        assert res["advanced"] and res["overridden"]

        # Moving back requires a reason.
        res = await call(c, "lifecycle_advance", project=slug, to_phase="design")
        assert res["advanced"] is False
        res = await call(
            c,
            "lifecycle_advance",
            project=slug,
            to_phase="design",
            override_reason="Client asked for a new module; redo design",
        )
        assert res["advanced"] and res["phase"] == "design"

        # ---- resources ---------------------------------------------------------
        rs = await c.read_resource(f"sdlc://projects/{slug}/status")
        assert '"phase": "design"' in rs.contents[0].text
        rs = await c.read_resource(f"sdlc://projects/{slug}/prd")
        assert "Product Requirements Document" in rs.contents[0].text
        rs = await c.read_resource(f"sdlc://projects/{slug}/backlog")
        assert big["key"] in rs.contents[0].text

        # ---- archive -----------------------------------------------------------
        await call(c, "project_archive", project=slug)
        assert "archived" in await fails(c, "requirement_add", project=slug, title="x")
        assert await call(c, "project_list") == []
        await call(c, "project_archive", project=slug, archived=False)

    with app.db.session() as s:
        evals = s.scalars(select(GateEvaluation).order_by(GateEvaluation.created_at)).all()
        overrides = [e for e in evals if e.override_reason]
        assert len(overrides) == 2 and all(e.advanced for e in overrides)
        assert sum(1 for e in evals if not e.advanced) >= 4


async def test_keys_are_per_project_and_never_reused(app: App) -> None:
    async with Client(app.server) as c:
        a = (await call(c, "project_create", name="Alpha", init_git=False))["slug"]
        b = (await call(c, "project_create", name="Beta", init_git=False))["slug"]
        r1 = await call(c, "requirement_add", project=a, title="One")
        r2 = await call(c, "requirement_add", project=a, title="Two")
        rb = await call(c, "requirement_add", project=b, title="One")
        assert (r1["key"], r2["key"], rb["key"]) == ("REQ-001", "REQ-002", "REQ-001")
        assert "not found" in await fails(c, "requirement_get", project=b, key="REQ-002")
        assert "no project" in await fails(c, "project_get", project="nope")


async def test_phase1_prompts_and_tool_count(app: App) -> None:
    async with Client(app.server) as c:
        prompts = {p.name for p in (await c.list_prompts()).prompts}
        assert {"kickoff_interview", "write_prd", "write_user_stories", "plan_sprint"} <= prompts
        msg = await c.get_prompt("write_prd", {"project": "demo"})
        assert "requirement_validate" in msg.messages[0].content.text
        tools = {t.name for t in (await c.list_tools()).tools}
        assert {
            "project_create",
            "lifecycle_advance",
            "requirement_validate",
            "story_create",
            "sprint_close",
            "traceability_matrix",
            "roadmap_generate",
        } <= tools
        listing = {t["name"]: t for t in await call(c, "toolsets_list")}
        for name in ("project", "requirements", "planning"):
            assert listing[name]["status"] == "available"
