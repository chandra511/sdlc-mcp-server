"""UX design: personas, screens, journeys, the design system, documents and what the frontend gets."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from sdlc_forge.app import App
from sdlc_forge.services import sampledata, ux

from .test_business_rules import ORDER, PRODUCT, USER
from .test_phase3_backend import call, fails


async def _project(c: Client, preset: str = "fastapi-react-postgres") -> tuple[str, list[str]]:
    slug = (await call(c, "project_create", name="Bakery", init_git=False, stack_preset=preset))["slug"]
    await call(c, "data_model_define", project=slug, entities=[USER, PRODUCT, ORDER])
    await call(
        c, "api_crud_design", project=slug, entity="Product", operations=["list", "get"], auth_required=False
    )
    await call(c, "api_crud_design", project=slug, entity="Order")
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
                priority="must",
            )
        )["key"]
        for t in ("Browse the menu", "Order for pickup", "Run the kitchen")
    ]
    return slug, keys


def _screens(keys: list[str]) -> list[dict[str, Any]]:
    return [
        {
            "name": "menu",
            "type": "catalogue",
            "entity": "Product",
            "fields": ["name", "price"],
            "action": {"label": "Order this", "entity": "Order"},
            "stories": [keys[0]],
        },
        {
            "name": "place_order",
            "type": "wizard",
            "entity": "Order",
            "roles": ["customer"],
            "nav": False,
            "steps": [
                {"title": "What", "fields": ["product_id", "quantity"]},
                {"title": "When", "fields": ["pickup_date"]},
            ],
            "stories": [keys[1]],
        },
        {"name": "kitchen", "type": "board", "entity": "Order", "roles": ["staff"], "stories": [keys[2]]},
        {
            "name": "pickups",
            "type": "calendar",
            "entity": "Order",
            "date_field": "pickup_date",
            "roles": ["staff"],
        },
        {
            "name": "overview",
            "type": "dashboard",
            "roles": ["staff", "admin"],
            "widgets": [
                {"entity": "Order", "kind": "by_state"},
                {"entity": "Order", "kind": "sum", "field": "total"},
                {"entity": "Product", "kind": "count"},
            ],
        },
    ]


def test_sample_data_is_realistic_and_follows_the_rules() -> None:
    name = {"name": "name", "type": "string", "max_length": 120, "unique": True, "min_length": 2}
    assert sampledata.samples(name, "Product")[0] == "Sourdough loaf"
    assert sampledata.samples({"name": "full_name", "type": "string"}, "User")[0] == "Olivia Martin"
    assert sampledata.samples({"name": "email", "type": "email"}, "User")[0] == "olivia.martin@example.com"
    prices = sampledata.samples({"name": "price", "type": "decimal", "min": 3, "max": 5}, "Product")
    assert prices and all(3 <= float(p) <= 5 for p in prices)
    assert sampledata.samples({"name": "sku", "type": "string", "pattern": "[A-Z]{3}"}, "Product") is None
    given = {"name": "flavour", "type": "string", "examples": ["Plain", "toolongvalue"], "max_length": 6}
    assert sampledata.samples(given, "Cake") == ["Plain"]
    assert sampledata.samples({"name": "name", "type": "string"}, "Room")[0] == "Room A"


def test_design_system_meets_contrast() -> None:
    pal = ux.palette(ux.theme_settings({"brand": "#ffd700"}))  # gold: unreadable on white as is
    assert ux.contrast(pal["light"]["primary"], pal["light"]["surface"]) >= ux.AA
    assert all(item["aa"] for item in ux.contrast_report(pal))
    css = ux.theme_css({"brand": "#2952cc", "mode": "auto", "radius": "large"})
    assert "--radius: 14px;" in css and "@media (prefers-color-scheme: dark)" in css
    assert "@media" not in ux.theme_css({"mode": "light"})


async def test_ux_design_is_checked_documented_and_generated(app: App) -> None:
    async with Client(app.server) as c:
        slug, keys = await _project(c)
        out = await call(
            c,
            "ux_personas_define",
            project=slug,
            personas=[
                {"name": "maya", "role": "customer", "goals": ["Order bread"], "devices": ["mobile"]},
                {"name": "tom", "role": "staff", "goals": ["Bake on time"]},
            ],
        )
        assert out["created"] == ["maya", "tom"]
        out = await call(c, "ux_screens_define", project=slug, screens=_screens(keys))
        out = await call(
            c,
            "ux_journeys_define",
            project=slug,
            journeys=[
                {
                    "name": "order",
                    "persona": "maya",
                    "steps": [{"screen": "menu"}, {"screen": "place_order"}],
                },
                {"name": "bake", "persona": "tom", "steps": [{"screen": "kitchen"}, {"screen": "pickups"}]},
            ],
        )
        review = out["review"]
        assert review["valid"] and review["counts"]["warning"] == 0, review["issues"]
        theme = await call(c, "ux_design_system_set", project=slug, brand_color="#c8763a", font="humanist")
        assert theme["adjusted"] and all(i["aa"] for i in theme["contrast"])

        root = Path(app.workspace.project_dir(slug))
        readme = (root / "docs/ux/README.md").read_text(encoding="utf-8")
        assert "```mermaid\njourney" in readme and "| Kitchen | board | `/kitchen` |" in readme
        wires = (root / "docs/ux/wireframes.html").read_text(encoding="utf-8")
        assert "Sourdough loaf" in wires and "Order this" in wires

        # the frontend gets the screens (who may use them, each role's home) and the theme
        await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        await call(c, "backend_add_auth", project=slug, default_role="customer")
        await call(c, "frontend_scaffold", project=slug)
        meta = json.loads((root / "frontend/src/screens.meta.json").read_text(encoding="utf-8"))
        by_name = {s["name"]: s for s in meta["screens"]}
        assert by_name["menu"]["roles"] == ["customer", "staff", "admin", "visitor"]  # public product list
        assert by_name["menu"]["action"] == {"label": "Order this", "entity": "Order", "field": "product_id"}
        assert by_name["kitchen"]["groupBy"] == "status" and by_name["kitchen"]["columns"][0] == "new"
        assert by_name["overview"]["widgets"][0]["field"] == "status"
        assert meta["home"]["staff"] == "/overview" and meta["home"]["customer"] == "/menu"
        assert "#c8763a" not in (root / "frontend/src/theme.css").read_text(encoding="utf-8")  # adjusted
        assert (root / "frontend/e2e/screens.spec.ts").is_file()

        # seed data reads like the real thing, with a demo account per role
        seed = (root / "backend/app/seed.py").read_text(encoding="utf-8")
        assert "'Sourdough loaf'," in seed and "demo_roles = ['customer', 'staff', 'admin']" in seed

        assert "frontend_install" in await fails(c, "ux_audit", project=slug)


BAD = [
    ({"name": "probe", "type": "board", "entity": "Product"}, "board-group"),
    ({"name": "probe", "type": "calendar", "entity": "Order", "date_field": "quantity"}, "calendar-date"),
    ({"name": "probe", "type": "list", "entity": "Nope"}, "screen-entity"),
    ({"name": "probe", "type": "list", "entity": "Order", "roles": ["visitor"]}, "screen-access"),
    ({"name": "probe", "type": "list", "entity": "Order", "fields": ["nope"]}, "unknown-field"),
    ({"name": "probe", "type": "list", "entity": "Order", "route": "/orders"}, "screen-route"),
    (
        {"name": "probe", "type": "form", "entity": "Order", "fields": ["quantity", "total"]},
        "field-not-writable",
    ),
    ({"name": "probe", "type": "form", "entity": "Order", "fields": ["quantity"]}, "form-missing-required"),
    (
        {"name": "probe", "type": "wizard", "entity": "Order", "steps": [{"fields": ["quantity"]}]},
        "wizard-steps",
    ),
    (
        {
            "name": "probe",
            "type": "dashboard",
            "widgets": [{"entity": "Order", "kind": "sum", "field": "status"}],
        },
        "widget-field",
    ),
    (
        {"name": "probe", "type": "catalogue", "entity": "Order", "action": {"entity": "Order"}},
        "action-relation",
    ),
    ({"name": "probe", "type": "list", "entity": "Order", "stories": ["STORY-999"]}, "unknown-story"),
]


@pytest.mark.parametrize(("screen", "rule"), BAD, ids=[r for _, r in BAD])
async def test_screen_checks(app: App, screen: dict[str, Any], rule: str) -> None:
    async with Client(app.server) as c:
        slug, _ = await _project(c)
        out = await call(c, "ux_screens_define", project=slug, screens=[screen])
        assert rule in {i["rule"] for i in out["review"]["issues"]}, out["review"]["issues"]


async def test_journeys_and_coverage(app: App) -> None:
    async with Client(app.server) as c:
        slug, keys = await _project(c)
        await call(c, "ux_personas_define", project=slug, personas=[{"name": "maya", "role": "customer"}])
        await call(c, "ux_screens_define", project=slug, screens=_screens(keys))
        out = await call(
            c,
            "ux_journeys_define",
            project=slug,
            journeys=[
                {"name": "peek", "persona": "maya", "steps": [{"screen": "kitchen"}, {"screen": "nope"}]}
            ],
        )
        rules = {i["rule"] for i in out["review"]["issues"]}
        assert {"journey-access", "journey-screen", "persona-goals"} <= rules
        removed = await call(c, "ux_remove", project=slug, kind="screens", name="kitchen")
        assert any(
            i["rule"] == "story-without-screen" and i["where"] == keys[2] for i in removed["review"]["issues"]
        )
        bad = await fails(c, "ux_personas_define", project=slug, personas=[{"name": "Bad Name"}])
        assert "snake_case" in bad
