"""Phase 4: React frontend generated from the API contract and data model.

``test_generated_frontend_works_end_to_end`` installs backend and frontend dependencies, then type-checks,
builds, lints and unit-tests the frontend and runs the Playwright end-to-end test in Chromium against the real
backend (a few minutes; needs PyPI and npm). Run it with ``SDLC_SLOW_TESTS=1``.
"""

from __future__ import annotations

import json
import os
from typing import Any

import pytest
from mcp import Client

from sdlc_forge.app import App
from sdlc_forge.services.codegen_ts import camel, humanize, ts_type

from .test_phase3_backend import _design, call, fails


def test_ts_type_mapping() -> None:
    assert ts_type({"type": "string"}) == "string"
    assert ts_type({"anyOf": [{"type": "integer"}, {"type": "null"}]}) == "number | null"
    assert ts_type({"enum": ["a", "b"]}) == '"a" | "b"'
    assert ts_type({"$ref": "#/components/schemas/OrderRead"}) == "OrderRead"
    assert ts_type({"type": "array", "items": {"type": "boolean"}}) == "Array<boolean>"
    assert ts_type({"type": "object", "additionalProperties": True}) == "Record<string, unknown>"
    assert (
        ts_type(
            {
                "type": "object",
                "required": ["a"],
                "properties": {"a": {"type": "string"}, "b-c": {"type": "number"}},
            }
        )
        == '{ a: string; "b-c"?: number }'
    )
    assert camel("list_orders") == "listOrders" and camel("auth_me") == "authMe"
    assert humanize("customer_id") == "Customer id" and humanize("OrderItem") == "Order item"


async def _scaffold_both(c: Client) -> str:
    slug = await _design(c)
    assert "backend_scaffold" in await fails(c, "frontend_scaffold", project=slug)
    await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
    await call(c, "backend_add_auth", project=slug)
    return slug


async def test_frontend_generated_from_design(app: App) -> None:
    async with Client(app.server) as c:
        slug = await _scaffold_both(c)
        out = await call(c, "frontend_scaffold", project=slug)
        assert out["generated"]["auth"] is True and out["generated"]["default_role"] == "customer"
        assert {e["name"] for e in out["generated"]["entities"]} == {"Order", "Product", "Tag"}
        root = app.workspace.project_dir(slug) / "frontend"
        for f in (
            "package.json",
            "vite.config.ts",
            "tsconfig.json",
            ".gitignore",
            "nginx.conf",
            "Dockerfile",
            "src/main.tsx",
            "src/App.tsx",
            "src/api/client.ts",
            "src/api/endpoints.ts",
            "src/api/types.ts",
            "src/entities.meta.json",
            "src/app.config.json",
            "e2e/app.spec.ts",
            "playwright.config.ts",
        ):
            assert (root / f).is_file(), f
        assert '"name": "bakery-frontend"' in (root / "package.json").read_text()
        assert "{{" not in (root / "vite.config.ts").read_text()

        types = (root / "src/api/types.ts").read_text()
        assert "export interface OrderCreate {" in types and 'status?: "new" | "paid";' in types
        user_read = types.split("export interface UserRead {")[1].split("}")[0]
        assert "password" not in user_read and "email: string;" in user_read

        endpoints = (root / "src/api/endpoints.ts").read_text()
        assert (
            "export function listOrders(query: { limit?: number; offset?: number; sort?: string } = {})"
            in endpoints
        )
        assert "Promise<T.OrderList>" in endpoints
        assert "export function deleteOrder(orderId: string | number): Promise<void>" in endpoints
        assert "`/api/v1/orders/${encodeURIComponent(String(orderId))}`" in endpoints
        assert "export function authLogin(body: { email: string; password: string })" in endpoints

        meta = json.loads((root / "src/entities.meta.json").read_text())
        order = next(e for e in meta["entities"] if e["name"] == "Order")
        create = {f["name"]: f for f in order["createFields"]}
        assert create["customer_id"]["reference"] == {"entity": "User", "currentUser": True}
        assert create["product_id"]["reference"] == {"entity": "Product"}
        assert create["quantity"]["required"] and not create["note"]["required"]
        assert "customer_id" not in {f["name"] for f in order["updateFields"]}
        product = next(e for e in meta["entities"] if e["name"] == "Product")
        assert product["ops"]["list"] == {"auth": False, "roles": [], "operationId": "list_products"}
        assert product["ops"]["create"]["roles"] == ["staff"]
        tag = next(e for e in meta["entities"] if e["name"] == "Tag")
        assert tag["idType"] == "uuid" and tag["route"] == "/tags"
        links = next(f for f in tag["createFields"] if f["name"] == "product_ids")
        assert links == {
            "name": "product_ids",
            "label": "Products",
            "type": "references",
            "required": False,
            "nullable": False,
            "reference": {"entity": "Product"},
        }
        assert "product_ids" in {f["name"] for f in tag["updateFields"]}
        assert "product_ids" not in {f["name"] for f in tag["listFields"]}
        tag_create = types.split("export interface TagCreate {")[1].split("}")[0]
        assert "product_ids?: Array<number>;" in tag_create
        assert "product_ids: Array<number>;" in types.split("export interface TagRead {")[1].split("}")[0]

        config = json.loads((root / "src/app.config.json").read_text())
        assert [f["name"] for f in config["registerFields"]] == ["email", "password", "full_name"]

        # Regeneration: unchanged files stay, edits are protected, custom routes are kept.
        again = await call(c, "frontend_generate", project=slug)
        assert again["created"] == [] and again["updated"] == [] and again["conflicts"] == []
        assert again["kept_existing"] == ["frontend/src/customRoutes.tsx"]
        page = await call(
            c, "frontend_add_page", project=slug, name="Reports", route="/reports", title="Reports"
        )
        routes = (root / "src/customRoutes.tsx").read_text()
        assert 'import ReportsPage from "./pages/custom/ReportsPage";' in routes
        assert '{ path: "/reports", element: <ReportsPage />, auth: true },' in routes
        assert page["page"].endswith("frontend/src/pages/custom/ReportsPage.tsx")
        assert "already exists" in await fails(
            c, "frontend_add_page", project=slug, name="Reports", route="/reports"
        )
        assert "PascalCase" in await fails(c, "frontend_add_page", project=slug, name="reports", route="/r")
        app_file = root / "src/App.tsx"
        app_file.write_text(app_file.read_text() + "\n// my change\n")
        await call(
            c,
            "api_design",
            project=slug,
            endpoints=[
                {"method": "GET", "path": "/api/v1/stats", "summary": "Stats", "response": {"type": "object"}}
            ],
        )
        regen = await call(c, "frontend_generate", project=slug)
        assert regen["conflicts"] == ["frontend/src/App.tsx"]
        assert "frontend/src/api/endpoints.ts" in regen["updated"]
        assert (
            "export function getStats(): Promise<Record<string, unknown>>"
            in (root / "src/api/endpoints.ts").read_text()
        )
        assert "my change" in app_file.read_text() and (root / "src/customRoutes.tsx").read_text() == routes


async def test_frontend_tools_need_install(app: App) -> None:
    async with Client(app.server) as c:
        slug = await _scaffold_both(c)
        await call(c, "frontend_scaffold", project=slug)
        for tool in ("frontend_build", "frontend_test", "frontend_lint"):
            assert "frontend_install" in await fails(c, tool, project=slug)


@pytest.mark.skipif(
    not os.environ.get("SDLC_SLOW_TESTS"), reason="set SDLC_SLOW_TESTS=1 (installs from npm/PyPI)"
)
async def test_generated_frontend_works_end_to_end(app: App) -> None:
    async with Client(app.server, read_timeout_seconds=3600) as c:
        slug = await _scaffold_both(c)
        assert (await call(c, "backend_install", project=slug))["ok"]
        assert (await call(c, "db_migration_create", project=slug, message="initial schema"))["ok"]
        await call(c, "frontend_scaffold", project=slug)
        steps: dict[str, Any] = {}
        for tool in ("frontend_install", "frontend_build", "frontend_lint", "frontend_test", "frontend_e2e"):
            steps[tool] = await call(c, tool, project=slug)
            assert steps[tool]["ok"], (tool, steps[tool].get("output_tail"), steps[tool].get("results"))
        assert steps["frontend_lint"]["problems"] == 0
        assert (
            steps["frontend_test"]["results"]["failed"] == 0
            and steps["frontend_test"]["results"]["total"] >= 15
        )
        assert steps["frontend_e2e"]["results"]["passed"] == 1
