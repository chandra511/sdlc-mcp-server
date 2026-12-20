"""Phase order: tools that change a project can't run ahead of its phase (services/phase_guard.py)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from mcp import Client

from sdlc_forge.app import App, build_app
from sdlc_forge.config import Settings
from sdlc_forge.services import phase_guard

from .test_phase3_backend import ENTITIES, call, fails


@pytest.fixture
def strict(settings: Settings) -> Iterator[App]:
    settings.policy.enforce_phase_order = True  # the server default; the shared fixture turns it off
    a = build_app(settings)
    yield a
    a.db.dispose()


@pytest.fixture
def following(settings: Settings) -> Iterator[App]:
    settings.policy.enforce_phase_order = True
    settings.toolsets_follow_phase = True  # both server defaults
    a = build_app(settings)
    yield a
    a.db.dispose()


async def _listed(c: Client) -> set[str]:
    return {t.name for t in (await c.list_tools()).tools}


async def _advance(c: Client, slug: str, *phases: str) -> None:
    for phase in phases:
        await call(
            c, "lifecycle_advance", project=slug, to_phase=phase, override_reason="gates tested elsewhere"
        )


async def test_tools_cannot_run_ahead_of_the_phase(strict: App) -> None:
    async with Client(strict.server) as c:
        slug = (await call(c, "project_create", name="Bakery", init_git=False))["slug"]  # no project yet

        res = await c.call_tool("data_model_define", {"project": slug, "entities": ENTITIES})
        assert res.is_error
        msg = res.content[0].text
        assert "data_model_define belongs to the design phase" in msg and "'bakery' is in inception" in msg
        assert "lifecycle_advance" in msg and "phase_tools" in msg
        # the refusal says what to do instead: each failing check of the next gate, and the tool to fix it
        assert "To finish the inception -> requirements gate" in msg
        assert "- stakeholder-identified:" in msg and "-> stakeholder_add" in msg
        assert "No tool from architecture that changes the project runs in inception." in msg
        detail = res.structured_content
        assert detail["reason"] == "ahead-of-phase" and detail["tool_phase"] == "design"
        assert detail["next_gate"]["to"] == "requirements"
        checks = {c["rule"]: c["fix"] for c in detail["next_gate"]["failing_checks"]}
        assert checks["vision-defined"].startswith("project_update") and all(checks.values())

        # read-only tools and the work of the current phase are fine
        assert (await call(c, "data_model_list", project=slug)) == []
        await call(
            c, "requirement_add", project=slug, title="Order bread", description="Customers order bread"
        )

        now = await call(c, "phase_tools", project=slug)
        assert now["phase"] == "inception" and now["enforced"] is True
        assert (
            "requirement_add" in now["can_run_now"]["requirements"]
            and "architecture" not in now["can_run_now"]
        )
        assert "data_model_define" in now["unlocks_later"]["design"]
        assert "backend_scaffold" in now["unlocks_later"]["implementation"]
        assert "release_publish" in now["unlocks_later"]["release"]

        # the refusal is in the audit log like any other failed call
        res = await c.call_tool("audit_query", {"tool": "data_model_define", "project": slug})
        events = res.structured_content
        events = events.get("result", events.get("events")) if isinstance(events, dict) else events
        assert events and events[0]["outcome"] == "error", events


async def test_a_delivery_walks_the_phases_in_order(strict: App) -> None:
    async with Client(strict.server) as c:
        slug = (await call(c, "project_create", name="Bakery", init_git=False))["slug"]
        await _advance(c, slug, "requirements", "design")
        await call(c, "data_model_define", project=slug, entities=ENTITIES)
        await call(c, "api_crud_design", project=slug, entity="Order")
        msg = await fails(c, "backend_scaffold", project=slug, db_engine="sqlite")
        assert "belongs to the implementation phase" in msg and "design -> implementation" in msg
        assert "- adr-accepted:" in msg and "-> adr_create" in msg  # what the design gate still needs

        await _advance(c, slug, "implementation")
        await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        # going back is allowed: the design can still change during implementation
        await call(c, "api_crud_design", project=slug, entity="Product", operations=["list", "get"])
        res = await c.call_tool("deploy", {"project": slug, "env": "staging"})
        assert res.is_error and "staging phase" in res.content[0].text
        # the same toolset may have something that fits now (here: nothing in deploy before staging)
        assert res.structured_content["runnable_now_in_toolset"] == {"toolset": "deploy", "tools": []}
        res = await c.call_tool("uat_checklist", {"project": slug})
        runnable = res.structured_content["runnable_now_in_toolset"]  # UAT waits for staging; tests don't
        assert res.is_error and runnable["toolset"] == "testing"
        assert "test_run" in runnable["tools"] and "uat_checklist" not in runnable["tools"]

    # environments: staging opens in staging, production only in release
    refusal = strict.phase_refusal
    async with Client(strict.server) as c:
        await _advance(c, slug, "testing", "staging")
    assert refusal("deploy", {"project": slug, "env": "staging"}) is None
    assert "release phase" in (refusal("deploy", {"project": slug, "env": "prod"}) or "")
    assert "release phase" in (refusal("promote", {"project": slug}) or "")  # to_env defaults to prod
    assert "release phase" in (refusal("rollback", {"project": slug, "env": "prod"}) or "")
    async with Client(strict.server) as c:
        await _advance(c, slug, "release")
    assert refusal("deploy", {"project": slug, "env": "prod"}) is None
    assert refusal("release_publish", {"project": slug, "version": "0.1.0"}) is None


async def test_a_project_opts_out_only_with_confirmation(strict: App) -> None:
    async with Client(strict.server) as c:
        slug = (await call(c, "project_create", name="Spike", init_git=False))["slug"]
        args = {
            "project": slug,
            "key": "require_phase_order",
            "value": "false",
            "reason": "throwaway prototype",
        }
        res = await call(c, "policy_set", **args)
        assert res["status"] == "confirmation_required"
        await call(c, "policy_set", **args, confirm_token=res["confirm_token"])

        await call(c, "data_model_define", project=slug, entities=ENTITIES)
        now = await call(c, "phase_tools", project=slug)
        assert now["enforced"] is False and any("not enforced" in n for n in now["notes"])


def test_every_tool_named_in_the_rules_exists(app: App) -> None:
    tools = {spec.name: t.name for t in app.toolsets.toolsets.values() for spec in t.tools}
    used = set(tools.values())
    assert used <= set(phase_guard.TOOLSET_PHASE), used - set(phase_guard.TOOLSET_PHASE)
    named = set(phase_guard.TOOL_PHASE) | set(phase_guard.ENV_ARGS)
    assert named <= set(tools), named - set(tools)
    assert set(phase_guard.TOOLSET_PHASE.values()) | set(phase_guard.TOOL_PHASE.values()) <= set(
        phase_guard.PHASES
    )


async def test_the_tool_list_follows_the_project_phase(following: App) -> None:
    async with Client(following.server) as c:
        listed = await _listed(c)
        assert {"project_create", "requirement_add", "story_create", "phase_tools", "doctor"} <= listed
        assert not listed & {"data_model_define", "backend_scaffold", "deploy", "release_publish"}
        start = len(listed)

        slug = (await call(c, "project_create", name="Bakery", init_git=False))["slug"]
        msg = await fails(c, "backend_scaffold", project=slug, db_engine="sqlite")
        assert "not in the tool list for the inception phase" in msg and "toolsets_enable(['backend'])" in msg

        await _advance(c, slug, "requirements", "design")  # the list switches after the call on the project
        listed = await _listed(c)
        assert {
            "data_model_define",
            "api_design",
            "ux_screens_define",
            "threat_add",
            "acceptance_define",
        } <= listed
        assert not listed & {"backend_scaffold", "sast_scan", "test_run", "deploy"}  # not yet: later phases
        await call(c, "data_model_define", project=slug, entities=ENTITIES)

        await _advance(c, slug, "implementation")
        listed = await _listed(c)
        assert {"backend_scaffold", "backend_generate", "test_run", "db_migrate", "commit"} <= listed
        assert "data_model_list" in listed and "data_model_define" not in listed  # the design is reference
        assert not listed & {"deploy", "ci_generate", "requirement_add"}

        # the agent can still load more by hand, and that stays across phase switches
        await c.call_tool("toolsets_enable", {"names": ["architecture"]})
        assert "data_model_define" in await _listed(c)
        await _advance(c, slug, "testing", "staging")
        listed = await _listed(c)
        assert {"deploy", "ci_generate", "image_build", "uat_checklist", "data_model_define"} <= listed
        assert "release_publish" not in listed and "backend_scaffold" not in listed
        await _advance(c, slug, "release")
        assert {"release_publish", "deploy", "handover_package"} <= await _listed(c)
        assert start < len(await _listed(c)) < sum(len(t.tools) for t in following.toolsets.toolsets.values())


def test_every_phase_lists_fewer_tools_than_the_whole_server(app: App) -> None:
    tools = [
        (spec.name, t.name, bool(spec.annotations and spec.annotations.read_only_hint))
        for t in app.toolsets.toolsets.values()
        for spec in t.tools
    ]
    sizes = {p: len(phase_guard.visible_tools(p, tools, ["prod"])) for p in phase_guard.PHASES}
    assert set(sizes) == set(phase_guard.PHASE_TOOLSETS)
    assert all(n < len(tools) * 0.7 for n in sizes.values()), sizes
    # every gate of a phase can be worked on with that phase's tools (spot checks)
    assert "requirements_approve" in phase_guard.visible_tools("requirements", tools, ["prod"])
    assert "sprint_plan" in phase_guard.visible_tools("design", tools, ["prod"])
    assert "sast_scan" in phase_guard.visible_tools("testing", tools, ["prod"])
    assert "dr_drill" in phase_guard.visible_tools("release", tools, ["prod"])


def test_every_gate_check_names_the_tool_that_fixes_it() -> None:
    from sdlc_forge.services import flow, gates

    rules = {r.id for rs in gates.GATES.values() for r in rs}
    assert rules <= set(flow.HINTS), rules - set(flow.HINTS)
