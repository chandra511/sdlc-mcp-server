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


async def _advance(c: Client, slug: str, *phases: str) -> None:
    for phase in phases:
        await call(
            c, "lifecycle_advance", project=slug, to_phase=phase, override_reason="gates tested elsewhere"
        )


async def test_tools_cannot_run_ahead_of_the_phase(strict: App) -> None:
    async with Client(strict.server) as c:
        slug = (await call(c, "project_create", name="Bakery", init_git=False))["slug"]  # no project yet

        msg = await fails(c, "data_model_define", project=slug, entities=ENTITIES)
        assert "data_model_define belongs to the design phase" in msg and "'bakery' is in inception" in msg
        assert "lifecycle_advance" in msg and "phase_tools" in msg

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

        await _advance(c, slug, "implementation")
        await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        # going back is allowed: the design can still change during implementation
        await call(c, "api_crud_design", project=slug, entity="Product", operations=["list", "get"])
        assert "staging phase" in await fails(c, "deploy", project=slug, env="staging")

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
