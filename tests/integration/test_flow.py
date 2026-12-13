"""Delivery flow: team stages with exit checks, sign-offs (confirmed by the user) that the lifecycle gates
require once the flow is started, and the status board."""

from __future__ import annotations

from pathlib import Path

from mcp import Client

from sdlc_forge.app import App
from sdlc_forge.services import flow

from .test_phase1_lifecycle import _add_good_requirements, call, failing

GIVEN = "Given a registered user, When they sign in with valid credentials, Then they reach the dashboard"


async def test_team_stages_signoffs_and_board(app: App) -> None:
    async with Client(app.server) as c:
        slug = (
            await call(
                c,
                "project_create",
                name="Tasks",
                init_git=False,
                vision="A shared task list for small teams who plan their week and see who does what.",
            )
        )["slug"]
        await call(c, "stakeholder_add", project=slug, name="Dana", role="product_owner", raci="A")

        # without the flow, no stage sign-off is needed
        gate = await call(c, "lifecycle_gates", project=slug)
        assert any(r["rule"] == "stages-signed-off" for g in gate["gates"] for r in g["rules"])

        board = await call(c, "flow_start", project=slug, owners={"analysis": "Ana", "ux": "Priya"})
        assert board["started"] and [s["stage"] for s in board["stages"]] == [st.id for st in flow.STAGES]
        stages = {s["stage"]: s for s in board["stages"]}
        assert stages["analysis"]["owner"] == "Ana" and stages["analysis"]["approver_role"] == "product owner"
        assert stages["analysis"]["state"] == "in_progress"  # the vision is there, requirements are not
        assert stages["release"]["state"] == "not_started"
        assert any(
            a.startswith("analysis: functional-requirements -> requirement_add")
            for a in board["next_actions"]
        )

        early = await call(c, "flow_signoff", project=slug, stage="analysis", approver="Dana")
        assert not early["signed_off"] and "functional-requirements" in early["failing"]

        await call(
            c,
            "lifecycle_advance",
            project=slug,
            to_phase="requirements",
            override_reason="Test setup: inception is covered by the Phase 1 tests",
        )
        keys = await _add_good_requirements(c, slug)
        await call(
            c,
            "requirements_approve",
            project=slug,
            keys=[keys["login"], keys["tasks"], keys["perf"], keys["sec"]],
        )
        for req in ("login", "tasks"):
            await call(
                c,
                "story_create",
                project=slug,
                title=f"Story for {req}",
                as_a="user",
                i_want=req,
                so_that="work gets done",
                priority="must",
                acceptance_criteria=[GIVEN],
                requirement_keys=[keys[req]],
            )

        # the requirements gate now passes on its own rules but waits for the analysts' sign-off
        res = await call(c, "lifecycle_advance", project=slug, to_phase="design")
        assert failing(res) == {"stages-signed-off"}, failing(res)
        status = await call(c, "flow_status", project=slug, write_file=False)
        assert status["phase_exit_blocked_by"] == ["analysis"]
        assert "analysis: ask the product owner to sign off (flow_signoff)" in status["next_actions"]

        # the sign-off is the user's: the first call only asks for confirmation
        ask = await call(
            c, "flow_signoff", project=slug, stage="analysis", approver="Dana", note="Agreed in review"
        )
        assert ask["status"] == "confirmation_required" and "Dana" in ask["summary"]
        done = await call(
            c,
            "flow_signoff",
            project=slug,
            stage="analysis",
            approver="Dana",
            note="Agreed in review",
            confirm_token=ask["confirm_token"],
        )
        assert done["signed_off"] and all(x["passed"] for x in done["checks"])

        res = await call(c, "lifecycle_advance", project=slug, to_phase="design")
        assert res["advanced"] and res["phase"] == "design"

        board = await call(c, "flow_status", project=slug)
        stages = {s["stage"]: s for s in board["stages"]}
        assert (
            stages["analysis"]["state"] == "signed_off" and stages["analysis"]["signed_off"]["by"] == "Dana"
        )
        assert board["phase_exit_blocked_by"] == ["architecture", "ux"]
        text = (Path(app.workspace.project_dir(slug)) / "docs/delivery/status.md").read_text(encoding="utf-8")
        assert "| analysis | Business analysts | Ana | requirements | 8/8 | [x] signed off | Dana," in text
        assert "## Next actions" in text and "### ux:" in text

        # a check that fails after the sign-off reopens the stage
        await call(c, "requirement_update", project=slug, key=keys["tasks"], status="draft")
        stages = {
            s["stage"]: s for s in (await call(c, "flow_status", project=slug, write_file=False))["stages"]
        }
        assert stages["analysis"]["state"] == "reopened"
