"""Requirements to design: a whole design proposal checked and applied at once, and story traceability."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from mcp import Client

from sdlc_forge.app import App

from .test_business_rules import ORDER, PRODUCT, USER
from .test_phase3_backend import call, fails


async def _project(c: Client) -> tuple[str, list[str]]:
    slug = (await call(c, "project_create", name="Bakery", init_git=False))["slug"]
    stories = [
        ("Browse the menu", "must"),
        ("Order for pickup", "must"),
        ("See daily takings", "should"),
    ]
    keys = [
        (
            await call(
                c,
                "story_create",
                project=slug,
                title=t,
                as_a="customer",
                i_want=t,
                so_that="x",
                priority=prio,
            )
        )["key"]
        for t, prio in stories
    ]
    return slug, keys


def _proposal(keys: list[str]) -> dict[str, Any]:
    return {
        "entities": [USER, PRODUCT, ORDER],
        "crud": [
            {
                "entity": "Product",
                "operations": ["list", "get"],
                "auth_required": False,
                "stories": [keys[0]],
            },
            {"entity": "Order", "stories": [keys[1]]},
        ],
        "endpoints": [
            {
                "method": "GET",
                "path": "/api/v1/reports/takings",
                "summary": "Daily takings",
                "roles": ["admin"],
                "stories": [keys[2]],
            }
        ],
        "personas": [{"name": "maya", "role": "customer", "goals": ["Order bread"]}],
        "screens": [
            {"name": "menu", "type": "catalogue", "entity": "Product", "stories": [keys[0]]},
            {
                "name": "place_order",
                "type": "form",
                "entity": "Order",
                "fields": ["product_id", "quantity", "pickup_date"],
                "stories": [keys[1]],
            },
        ],
        "journeys": [
            {"name": "order", "persona": "maya", "steps": [{"screen": "menu"}, {"screen": "place_order"}]}
        ],
        "theme": {"brand": "#c8763a"},
    }


async def test_proposal_is_checked_as_a_whole_and_applied(app: App) -> None:
    async with Client(app.server) as c:
        slug, keys = await _project(c)
        fmt = await call(c, "design_proposal_format")
        assert {"entities", "crud", "screens"} <= set(fmt["format"]) and fmt["example"]

        # gaps and bad links are errors; nothing is stored
        bad = _proposal(keys)
        bad["screens"] = [{**bad["screens"][0], "stories": [keys[0], "STORY-999"]}]
        bad["journeys"] = []
        out = await call(c, "design_apply", project=slug, proposal=bad, dry_run=False)
        rules = {(i["rule"], i.get("where")) for i in out["issues"] if i["severity"] == "error"}
        assert not out["applied"]
        assert ("unknown-story", "screen menu") in rules
        assert ("story-without-screen", keys[1]) in rules
        assert not await call(c, "data_model_list", project=slug)

        # a good proposal: dry run first, then applied
        out = await call(c, "design_apply", project=slug, proposal=_proposal(keys))
        assert out["counts"]["error"] == 0 and not out["applied"], out["issues"]
        assert not await call(c, "data_model_list", project=slug)
        out = await call(c, "design_apply", project=slug, proposal=_proposal(keys), dry_run=False)
        assert out["applied"] and out["coverage"]["must_designed"] == 2
        assert set(out["changes"]["entities"]["created"]) == {"User", "Product", "Order"}
        root = Path(app.workspace.project_dir(slug))
        assert (root / "docs/api/openapi.yaml").is_file() and (root / "docs/ux/wireframes.html").is_file()
        assert keys[1] in (root / "docs/api/openapi.yaml").read_text(encoding="utf-8")  # x-requirements

        # story traceability: tests count once a test names the story and is not just a skipped stub
        trace = await call(c, "traceability_stories", project=slug)
        row = {r["story"]: r for r in trace["rows"]}
        assert "GET /api/v1/products" in row[keys[0]]["endpoints"] and row[keys[0]]["screens"] == ["menu"]
        assert "GET /api/v1/reports/takings" in row[keys[2]]["endpoints"]
        assert {g["type"] for g in trace["gaps"]} == {"story-without-test"}
        tests = root / "backend/tests/acceptance"
        tests.mkdir(parents=True)
        key0 = keys[0].lower().replace("-", "_")
        (tests / f"test_{key0}.py").write_text(
            "import pytest\n\ndef test_menu():\n    pytest.skip('not written yet')\n", encoding="utf-8"
        )
        (tests / "test_orders.py").write_text(
            f'"""{keys[1]}: order for pickup."""\n\ndef test_order():\n    assert True\n', encoding="utf-8"
        )
        trace = await call(c, "traceability_stories", project=slug)
        row = {r["story"]: r for r in trace["rows"]}
        assert row[keys[0]]["tests"] == [] and row[keys[0]]["test_stubs"]
        assert row[keys[1]]["tests"] == ["backend/tests/acceptance/test_orders.py"]
        assert trace["summary"]["must_tested"] == 1
        assert "| " + keys[1] in (root / "docs/traceability-stories.md").read_text(encoding="utf-8")


async def test_endpoint_links_must_name_real_stories(app: App) -> None:
    async with Client(app.server) as c:
        slug, _ = await _project(c)
        await call(c, "data_model_define", project=slug, entities=[USER, PRODUCT])
        msg = await fails(
            c,
            "api_design",
            project=slug,
            endpoints=[{"method": "GET", "path": "/api/v1/x", "requirement_keys": ["STORY-404"]}],
        )
        assert "STORY-404" in msg
        assert "unknown proposal parts" in await fails(
            c, "design_apply", project=slug, proposal={"bogus": []}
        )


async def test_mistakes_in_a_proposal_are_reported_not_ignored(app: App) -> None:
    async with Client(app.server) as c:
        slug, keys = await _project(c)
        # an option that does not exist ("required" instead of nullable) is an error, not silently dropped
        typo = {"name": "Note", "fields": [{"name": "body", "type": "text", "required": True}]}
        msg = await fails(c, "design_apply", project=slug, proposal={"entities": [typo]})
        assert "entities[Note].fields.0.required: Extra inputs are not permitted" in msg
        assert "Extra inputs" in await fails(c, "data_model_define", project=slug, entities=[typo])
        assert "screens[menu].colour" in await fails(
            c,
            "design_apply",
            project=slug,
            proposal={"screens": [{"name": "menu", "type": "list", "colour": 1}]},
        )
        # a field named like a type would break the generated models
        shadow = {"name": "Visit", "fields": [{"name": "date", "type": "date"}]}
        out = await call(c, "design_apply", project=slug, proposal={"entities": [shadow]})
        assert any(i["rule"] == "reserved-name" and "visit_date" in i["message"] for i in out["issues"])
        # CRUD in a proposal adds the workflow's transition endpoints, like api_crud_design
        out = await call(c, "design_apply", project=slug, proposal=_proposal(keys), dry_run=False)
        assert out["applied"]
        paths = {f"{e['method']} {e['path']}" for e in await call(c, "api_list", project=slug)}
        assert any("/transitions/" in p for p in paths), paths
