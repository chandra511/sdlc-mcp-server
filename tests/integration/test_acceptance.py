"""Acceptance tests from acceptance criteria: scenarios checked against the design, generated as Playwright
specs, results read per story and criterion, and the release gate."""

from __future__ import annotations

from pathlib import Path

from mcp import Client

from sdlc_forge.app import App
from sdlc_forge.db.models import TestRun
from sdlc_forge.services import acceptance
from sdlc_forge.services.common import get_project

from .test_business_rules import ORDER, PRODUCT, USER
from .test_phase3_backend import call, fails

CRITERIA = [
    "Given I am a customer, When I order for tomorrow, Then the order is new",
    "Given I am a customer, When I pick a past date, Then the order is refused",
]
SETUP = [
    {"as": "customer"},
    {"request": "GET /api/v1/auth/me", "save": {"me": "id"}},
    {"request": "GET /api/v1/products", "save": {"product": "items.0.id"}},
]


async def _project(c: Client) -> tuple[str, str]:
    slug = (await call(c, "project_create", name="Bakery", init_git=False))["slug"]
    await call(c, "data_model_define", project=slug, entities=[USER, PRODUCT, ORDER])
    await call(
        c, "api_crud_design", project=slug, entity="Product", operations=["list", "get"], auth_required=False
    )
    await call(c, "api_crud_design", project=slug, entity="Order")
    await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
    await call(c, "backend_add_auth", project=slug, default_role="customer")
    key = (
        await call(
            c,
            "story_create",
            project=slug,
            title="Order for pickup",
            as_a="customer",
            i_want="to order bread",
            so_that="it is ready",
            priority="must",
            acceptance_criteria=CRITERIA,
        )
    )["key"]
    return slug, key


async def test_scenarios_are_checked_generated_and_gate_the_release(app: App) -> None:
    async with Client(app.server) as c:
        slug, key = await _project(c)
        order = {"customer_id": "{me}", "product_id": "{product}", "quantity": 2}
        out = await call(
            c,
            "acceptance_define",
            project=slug,
            story=key,
            scenarios=[
                {
                    "name": "order for tomorrow",
                    "criterion": 1,
                    "steps": [
                        *SETUP,
                        {
                            "request": "POST /api/v1/orders",
                            "body": {**order, "pickup_date": "{tomorrow}"},
                            "status": 201,
                            "json": {"status": "new"},
                        },
                    ],
                }
            ],
        )
        assert out["review"]["valid"], out["review"]["issues"]
        assert [i["rule"] for i in out["review"]["issues"]] == ["criterion-untested"]  # criterion 2

        bad = await call(
            c,
            "acceptance_define",
            project=slug,
            story=key,
            scenarios=[
                {
                    "name": "broken",
                    "criterion": 2,
                    "steps": [
                        {"as": "chef"},
                        {"request": "POST /api/v1/nope", "status": 201},
                        {"request": "GET /api/v1/orders/{order}", "status": 200},
                        {"request": "get /api/v1/orders"},
                    ],
                }
            ],
        )
        rules = {i["rule"] for i in bad["review"]["issues"] if i["severity"] == "error"}
        assert rules == {"unknown-role", "unknown-endpoint", "unknown-variable", "bad-request"}
        assert "no-expectation" not in rules
        nothing = await call(
            c,
            "acceptance_define",
            project=slug,
            story=key,
            scenarios=[{"name": "broken", "criterion": 2, "steps": [{"as": "customer"}]}],
        )
        assert "no-expectation" in {i["rule"] for i in nothing["review"]["issues"]}

        assert "criterion must be 1..2" in await fails(
            c,
            "acceptance_define",
            project=slug,
            story=key,
            scenarios=[{"name": "x", "criterion": 3, "steps": [{}]}],
        )
        assert "open not allowed in api steps" in await fails(
            c,
            "acceptance_define",
            project=slug,
            story=key,
            scenarios=[{"name": "x", "criterion": 1, "steps": [{"open": "/menu"}]}],
        )
        await call(
            c,
            "acceptance_define",
            project=slug,
            story=key,
            scenarios=[
                {
                    "name": "broken",
                    "criterion": 2,
                    "steps": [
                        *SETUP,
                        {
                            "request": "POST /api/v1/orders",
                            "body": {**order, "pickup_date": "{yesterday}"},
                            "status": 422,
                        },
                    ],
                },
                {
                    "name": "order on the menu",
                    "criterion": 1,
                    "kind": "ui",
                    "steps": [
                        {"as": "customer"},
                        {"open": "/menu"},
                        {"click": "Order this"},
                        {"see": "Quantity"},
                    ],
                },
            ],
        )
        listing = await call(c, "acceptance_list", project=slug)
        assert listing["review"]["valid"] and len(listing["scenarios"][key]) == 3
        assert listing["gaps"] == [{"story": key, "message": "not run yet"}]

        # generated Playwright specs (needs the frontend's Playwright set-up)
        with app.db.session() as s:
            p = get_project(s, slug)
            assert "frontend_scaffold" in str(_raises(lambda: acceptance.generate(s, app.workspace, p)))
        await call(c, "frontend_scaffold", project=slug)
        with app.db.session() as s:
            gen = acceptance.generate(s, app.workspace, get_project(s, slug))
        root = Path(app.workspace.project_dir(slug))
        spec = (root / "frontend/e2e/acceptance" / f"{key.lower()}.spec.ts").read_text(encoding="utf-8")
        assert gen["written"] == [f"{slug}/frontend/e2e/acceptance/{key.lower()}.spec.ts"]
        assert f'apiScenario("{key} AC1 order for tomorrow"' in spec and "uiScenario(" in spec
        assert "// Given I am a customer, When I pick a past date" in spec
        assert "export function apiScenario" in (root / "frontend/e2e/acceptance/support.ts").read_text(
            "utf-8"
        )

        # results per story and criterion, from Playwright's JUnit report
        junit = root / "frontend/test-results/acceptance-junit.xml"
        junit.parent.mkdir(parents=True, exist_ok=True)
        junit.write_text(
            '<testsuites><testsuite name="acceptance">'
            f'<testcase name="{key} AC1 order for tomorrow"/>'
            f'<testcase name="{key} AC1 order on the menu"/>'
            f'<testcase name="{key} AC2 broken"><failure message="expected 422, got 201"/></testcase>'
            "</testsuite></testsuites>",
            encoding="utf-8",
        )
        cases = acceptance._cases(junit)
        assert [(x["criterion"], x["status"]) for x in cases] == [(1, "passed"), (1, "passed"), (2, "failed")]

        # the release gate needs every criterion of every MUST story passing in the latest run
        def gate() -> list[str]:
            with app.db.session() as s:
                p = get_project(s, slug)
                return [g["message"] for g in acceptance.status(s, p)["gaps"]]

        def record(ok: bool, failed: int) -> None:
            with app.db.session() as s:
                p = get_project(s, slug)
                stories = {key: {"passed": 3 - failed, "failed": failed, "skipped": 0, "criteria": {}}}
                s.add(
                    TestRun(
                        project_id=p.id,
                        kind="acceptance",
                        tool="playwright",
                        ok=ok,
                        details={"stories": stories},
                    )
                )

        record(False, 1)
        assert gate() == ["1 scenario(s) failing"]
        record(True, 0)
        assert gate() == []
        trace = await call(c, "traceability_stories", project=slug, write_file=False)
        assert trace["rows"][0]["tests"] == [f"frontend/e2e/acceptance/{key.lower()}.spec.ts"]

        removed = await call(c, "acceptance_remove", project=slug, story=key, name="broken")
        assert any(i["rule"] == "criterion-untested" for i in removed["review"]["issues"])
        assert gate() == ["criteria without a scenario: [2]"]


def _raises(fn) -> Exception | None:  # type: ignore[no-untyped-def]
    try:
        fn()
    except Exception as exc:
        return exc
    return None
