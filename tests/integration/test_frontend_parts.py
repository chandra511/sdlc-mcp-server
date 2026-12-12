"""frontend_add_component and frontend_add_form.

The generated code is checked by the generated projects' own tooling (Vitest, ESLint, tsc/next build); these
tests check what the tools write and their guard rails without installing npm packages.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp import Client

from sdlc_forge.app import App

from .test_golden_templates import _generate
from .test_phase3_backend import call, fails


@pytest.mark.parametrize("preset", ["fastapi-react-postgres", "fastapi-nextjs-postgres"])
async def test_component_and_form(app: App, preset: str) -> None:
    async with Client(app.server) as c:
        slug = await _generate(c, preset)
        fe = Path(app.workspace.project_path(slug, "frontend"))
        next_js = "nextjs" in preset

        out = await call(
            c,
            "frontend_add_component",
            project=slug,
            name="PriceTag",
            props=[
                {"name": "label", "type": "string"},
                {"name": "onBuy", "type": "callback"},
                {"name": "badge", "type": "node", "required": False},
            ],
        )
        assert out["files"] == [
            "frontend/src/components/custom/PriceTag.tsx",
            "frontend/src/components/custom/PriceTag.test.tsx",
        ]
        component = (fe / "src/components/custom/PriceTag.tsx").read_text()
        assert "export interface PriceTagProps" in component and "badge?: ReactNode;" in component
        assert ('"use client";' in component) == next_js
        test = (fe / "src/components/custom/PriceTag.test.tsx").read_text()
        assert 'render(<PriceTag label={"Example"} badge={<span>child</span>} onBuy={onBuy} />);' in test
        assert "toHaveBeenCalledOnce" in test
        assert "already exists" in await fails(c, "frontend_add_component", project=slug, name="PriceTag")
        assert "PascalCase" in await fails(c, "frontend_add_component", project=slug, name="price")
        bad = [{"name": "x", "type": "Date"}]
        assert "type must be one of" in await fails(
            c, "frontend_add_component", project=slug, name="A1", props=bad
        )

        pkg = json.loads((fe / "package.json").read_text())
        assert "react-hook-form" not in pkg["dependencies"]
        form = await call(c, "frontend_add_form", project=slug, entity="Order")
        assert form["fields"] == ["status", "quantity", "note", "product_id"]
        assert form["skipped_fields"] == ["customer_id"]  # filled in for the signed-in user
        text = (fe / "src/components/forms/OrderForm.tsx").read_text()
        assert 'status: z.enum(["new", "paid"], { error: "Required" }).optional(),' in text
        assert 'quantity: z.number({ error: "Required" }).int(),' in text
        assert 'register("quantity", { setValueAs: toNumber })' in text
        assert ('"use client";' in text) == next_js
        assert "fireEvent" not in (fe / "src/components/forms/OrderForm.test.tsx").read_text()
        pkg = json.loads((fe / "package.json").read_text())
        for name, version in form["packages"].items():
            assert pkg["dependencies"][name] == version
        assert list(pkg["dependencies"]) == sorted(pkg["dependencies"])

        # frontend_generate keeps the packages; the form is the developer's
        await call(c, "frontend_generate", project=slug)
        assert "zod" in json.loads((fe / "package.json").read_text())["dependencies"]

        edit = await call(c, "frontend_add_form", project=slug, entity="Order", operation="update")
        assert edit["files"][0].endswith("OrderEditForm.tsx")
        product = await call(c, "frontend_add_form", project=slug, entity="Product")
        assert "name" in product["fields"]
        assert "already exists" in await fails(c, "frontend_add_form", project=slug, entity="Order")
        assert "entities with CRUD endpoints" in await fails(
            c, "frontend_add_form", project=slug, entity="User"
        )


async def test_frontend_parts_need_a_frontend(app: App) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="NoFe", init_git=False))["slug"]
        assert "frontend_scaffold" in await fails(c, "frontend_add_component", project=slug, name="Card")
        assert "frontend_scaffold" in await fails(c, "frontend_add_form", project=slug, entity="Order")
