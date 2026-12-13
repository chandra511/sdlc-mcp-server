"""Phase 2 acceptance: architecture, ADRs, data model, API design, threat model, design gate."""

from __future__ import annotations

from typing import Any

import yaml
from mcp import Client

from sdlc_forge.app import App

GHERKIN = "Given a user When they act Then it works"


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


def rules(report: dict[str, Any]) -> set[str]:
    return {i["rule"] for i in report["issues"] if i["severity"] == "error"}


async def _project_in_design(c: Client) -> tuple[str, dict[str, str]]:
    slug = (
        await call(
            c,
            "project_create",
            name="Shop",
            init_git=False,
            vision="A small online shop for a local bakery to take pre-orders.",
        )
    )["slug"]
    keys = {
        "orders": (
            await call(
                c,
                "requirement_add",
                project=slug,
                title="Customers place pre-orders",
                priority="must",
                acceptance_criteria=["Order is stored"],
            )
        )["key"],
        "perf": (
            await call(
                c,
                "requirement_add",
                project=slug,
                type="non_functional",
                nfr_category="performance",
                title="p95 latency below 300 ms",
                priority="must",
                acceptance_criteria=["k6 p95 < 300 ms"],
            )
        )["key"],
        "sec": (
            await call(
                c,
                "requirement_add",
                project=slug,
                type="non_functional",
                nfr_category="security",
                title="OWASP ASVS level 1",
                priority="should",
                acceptance_criteria=["0 open L1 items"],
            )
        )["key"],
    }
    for phase in ("requirements", "design"):
        await call(
            c,
            "lifecycle_advance",
            project=slug,
            to_phase=phase,
            override_reason="Test setup: requirements gates are covered by the Phase 1 tests",
        )
    return slug, keys


async def test_design_phase_end_to_end(app: App) -> None:
    async with Client(app.server) as c:
        slug, keys = await _project_in_design(c)
        root = app.workspace.project_dir(slug)

        # ---- gate starts failing on every design rule ----------------------------
        res = await call(c, "lifecycle_advance", project=slug, to_phase="implementation")
        assert failing(res) == {
            "adr-accepted",
            "architecture-defined",
            "data-model-valid",
            "api-designed",
            "threat-model",
            "nfrs-addressed",
            "ux-designed",
            "sprint-planned",
        }

        # ---- components and diagrams ---------------------------------------------
        out = await call(
            c,
            "component_add",
            project=slug,
            name="Customer",
            kind="person",
            relations=[{"to": "Web", "label": "orders bread", "protocol": "HTTPS"}],
        )
        assert out["warnings"] == ["relation target(s) not defined yet: Web"]
        await call(
            c,
            "component_add",
            project=slug,
            name="Web",
            kind="frontend",
            technology="React + Vite",
            responsibilities=["Order UI"],
            relations=[{"to": "API", "label": "calls", "protocol": "HTTPS/JSON"}],
        )
        await call(
            c,
            "component_add",
            project=slug,
            name="API",
            kind="service",
            technology="FastAPI",
            relations=[
                {"to": "DB", "label": "reads/writes", "protocol": "SQL/TLS"},
                {"to": "Mailer", "label": "sends receipts", "protocol": "SMTP"},
            ],
        )
        await call(c, "component_add", project=slug, name="DB", kind="database", technology="PostgreSQL 16")
        await call(
            c, "component_add", project=slug, name="Mailer", kind="external", description="Email provider"
        )
        assert "kind" in await fails(c, "component_add", project=slug, name="X", kind="blob")
        assert "itself" in await fails(
            c, "component_add", project=slug, name="Loop", kind="service", relations=[{"to": "Loop"}]
        )

        ctx = (await call(c, "architecture_diagram", project=slug, level="context"))["diagram"]
        assert (
            ctx.startswith("flowchart LR") and "n_customer" in ctx and "n_mailer" in ctx and "n_db" not in ctx
        )
        cont = (await call(c, "architecture_diagram", project=slug, level="container"))["diagram"]
        assert "subgraph" in cont and 'n_api -->|"reads/writes [SQL/TLS]"| n_db' in cont

        # ---- ADRs ------------------------------------------------------------------
        adr = await call(
            c,
            "adr_create",
            project=slug,
            title="Use FastAPI and PostgreSQL",
            context="Small team, Python skills, relational data.",
            alternatives=[
                {"name": "Django", "pros": ["batteries"], "cons": ["heavier"]},
                {"name": "FastAPI", "pros": ["async", "OpenAPI"]},
            ],
            requirement_keys=[keys["orders"]],
        )
        assert adr["number"] == 1 and adr["status"] == "proposed"
        assert "consequences" in await fails(c, "adr_update", project=slug, number=1, status="accepted")
        acc = await call(
            c,
            "adr_update",
            project=slug,
            number=1,
            status="accepted",
            decision="FastAPI + Postgres",
            consequences="Async Python; team must learn SQLAlchemy 2.0.",
            deciders=["Dana"],
        )
        assert acc["decided_on"]
        adr_file = root / acc["file"]
        text = adr_file.read_text(encoding="utf-8")
        assert "ADR-0001: Use FastAPI and PostgreSQL" in text and "**accepted**" in text and "Django" in text
        assert "ADR-0001" in (root / "docs/adr/README.md").read_text(encoding="utf-8")
        assert "not found" in await fails(c, "adr_update", project=slug, number=9, title="x")

        sup = await call(
            c,
            "adr_supersede",
            project=slug,
            number=1,
            title="Use FastAPI with PostgreSQL 16",
            context="Need JSONB.",
            decision="Pin PostgreSQL 16",
            consequences="Managed PG16 needed",
        )
        assert sup["superseded"]["status"] == "superseded" and sup["superseded"]["superseded_by"] == 2
        assert sup["new"]["supersedes"] == 1
        assert "superseded" in await fails(c, "adr_update", project=slug, number=1, status="accepted")
        assert [a["number"] for a in await call(c, "adr_list", project=slug, status="accepted")] == [2]

        # ---- data model ------------------------------------------------------------
        bad = await call(
            c,
            "data_model_define",
            project=slug,
            entities=[
                {
                    "name": "Product",
                    "fields": [
                        {"name": "price", "type": "float"},
                        {"name": "status", "type": "enum"},
                        {"name": "id", "type": "integer"},
                    ],
                },
                {
                    "name": "Customer",
                    "relations": [{"name": "orders", "target": "Order", "kind": "one_to_many"}],
                },
                {"name": "Order", "relations": [{"name": "product", "target": "Ghost"}]},
            ],
        )
        v = bad["validation"]
        assert not v["valid"]
        assert {
            "enum-without-values",
            "implicit-column",
            "unknown-target",
            "one-to-many-without-fk",
        } <= rules(v)
        assert "float-for-money" in {i["rule"] for i in v["issues"]}
        assert "PascalCase" in await fails(
            c, "data_model_define", project=slug, entities=[{"name": "order_item"}]
        )

        good = await call(
            c,
            "data_model_define",
            project=slug,
            replace=True,
            entities=[
                {
                    "name": "User",
                    "fields": [
                        {"name": "email", "type": "email", "unique": True},
                        {"name": "password_hash", "type": "string", "max_length": 255},
                        {
                            "name": "role",
                            "type": "enum",
                            "enum_values": ["customer", "staff"],
                            "default": "customer",
                        },
                    ],
                },
                {
                    "name": "Product",
                    "fields": [
                        {"name": "name", "type": "string", "max_length": 120},
                        {"name": "price", "type": "decimal", "precision": 10, "scale": 2},
                    ],
                },
                {
                    "name": "Order",
                    "soft_delete": True,
                    "fields": [
                        {"name": "status", "type": "enum", "enum_values": ["new", "paid", "collected"]},
                        {"name": "note", "type": "text", "nullable": True},
                    ],
                    "relations": [
                        {"name": "customer", "target": "User", "on_delete": "cascade"},
                        {"name": "product", "target": "Product"},
                    ],
                    "indexes": [{"columns": ["customer_id", "status"]}],
                },
                {
                    "name": "Tag",
                    "fields": [{"name": "label", "type": "string", "max_length": 40}],
                    "relations": [{"name": "products", "target": "Product", "kind": "many_to_many"}],
                },
            ],
        )
        assert good["validation"]["valid"], good["validation"]["issues"]
        assert set(good["removed"]) == {"Customer"}
        erd = good["er_diagram"]
        assert 'User ||--o{ Order : "customer"' in erd and "int customer_id FK" in erd
        assert 'Tag }o--o{ Product : "products"' in erd
        cols = {e["name"]: e for e in await call(c, "data_model_list", project=slug)}["Order"]["columns"]
        names = [col["name"] for col in cols]
        assert names[0] == "id" and "customer_id" in names and "deleted_at" in names
        assert "set_null" in await fails(
            c,
            "data_model_define",
            project=slug,
            entities=[
                {"name": "Bad", "relations": [{"name": "x", "target": "Ghost", "on_delete": "sideways"}]}
            ],
        )

        # ---- API design --------------------------------------------------------------
        crud = await call(
            c,
            "api_crud_design",
            project=slug,
            entity="Order",
            component="API",
            requirement_keys=[keys["orders"]],
        )
        assert len(crud["created"]) == 5 and "GET /api/v1/orders/{order_id}" in crud["created"]
        await call(
            c,
            "api_crud_design",
            project=slug,
            entity="Product",
            operations=["list", "get"],
            auth_required=False,
            component="API",
        )
        login = await call(
            c,
            "api_design",
            project=slug,
            endpoints=[
                {
                    "method": "POST",
                    "path": "/api/v1/auth/login",
                    "summary": "Log in",
                    "auth_required": False,
                    "request_body": {"type": "object", "properties": {"email": {"type": "string"}}},
                    "response": {"type": "object", "properties": {"access_token": {"type": "string"}}},
                    "component": "API",
                },
                {
                    "method": "DELETE",
                    "path": "/api/v1/products/{product_id}",
                    "summary": "Delete product",
                    "roles": ["staff"],
                    "component": "API",
                },
            ],
        )
        lint_rules = {i["rule"] for i in login["lint"]["issues"]}
        assert login["lint"]["valid"] and "public-write" not in lint_rules

        spec_path = root / "docs/api/openapi.yaml"
        spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
        assert spec["openapi"] == "3.1.0" and spec["info"]["title"] == "Shop API"
        create = spec["paths"]["/api/v1/orders"]["post"]
        assert create["requestBody"]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/OrderCreate"
        }
        assert set(create["responses"]) == {"201", "401", "422"} and create["x-requirements"] == [
            keys["orders"]
        ]
        get_one = spec["paths"]["/api/v1/orders/{order_id}"]["get"]
        assert get_one["parameters"][0]["schema"] == {"type": "integer", "format": "int32"}
        assert "404" in get_one["responses"]
        assert spec["paths"]["/api/v1/products"]["get"]["security"] == []
        assert "403" in spec["paths"]["/api/v1/products/{product_id}"]["delete"]["responses"]
        schemas = spec["components"]["schemas"]
        assert "customer_id" in schemas["OrderCreate"]["required"]
        assert "id" not in schemas["OrderCreate"]["properties"]
        assert schemas["OrderRead"]["properties"]["status"]["enum"] == ["new", "paid", "collected"]
        assert schemas["OrderRead"]["properties"]["note"] == {"anyOf": [{"type": "string"}, {"type": "null"}]}

        broken = await call(
            c,
            "api_design",
            project=slug,
            write_spec=False,
            endpoints=[
                {
                    "method": "GET",
                    "path": "/api/v1/things",
                    "request_body": "thing-create",
                    "response": "Ghost.read",
                    "operation_id": "list_orders",
                },
                {"method": "POST", "path": "/v2/getStuff", "summary": "x", "auth_required": False},
            ],
        )
        assert {"bad-schema-ref", "unknown-entity", "body-not-allowed", "duplicate-operation-id"} <= rules(
            broken["lint"]
        )
        warn = {i["rule"] for i in broken["lint"]["issues"] if i["severity"] == "warning"}
        assert {"no-version-prefix", "verb-in-path", "path-case", "public-write", "missing-body"} <= warn
        assert "invalid path" in await fails(
            c, "api_design", project=slug, endpoints=[{"method": "GET", "path": "/api/{Bad Param}"}]
        )
        await call(c, "api_endpoint_remove", project=slug, method="GET", path="/api/v1/things")
        await call(c, "api_endpoint_remove", project=slug, method="POST", path="/v2/getStuff")

        # ---- contract drift ---------------------------------------------------------
        val = await call(c, "api_validate", project=slug)
        assert val["valid"] and val["drift"]["status"] == "no-backend"
        app.workspace.write_text(
            root / "backend/app/api/orders.py",
            (
                "from fastapi import APIRouter\n"
                'router = APIRouter(prefix="/orders")\n\n'
                '@router.get("/")\nasync def list_orders(): ...\n\n'
                '@router.get("/{id}")\nasync def get_order(id: int): ...\n\n'
                '@router.post("/{id}/refund")\nasync def refund(id: int): ...\n'
            ),
        )
        app.workspace.write_text(
            root / "backend/app/main.py", 'app.include_router(orders.router, prefix="/api/v1")\n'
        )
        drift = (await call(c, "api_validate", project=slug))["drift"]
        assert drift["status"] == "drift" and drift["implemented_routes"] == 3
        assert "POST /api/v1/orders" in drift["designed_not_implemented"]
        assert "GET /api/v1/orders" not in drift["designed_not_implemented"]
        assert any("refund" in r for r in drift["implemented_not_designed"])

        # ---- threat model -------------------------------------------------------------
        gen = await call(c, "threat_model_generate", project=slug)
        titles = [t["title"] for t in gen["created"]]
        assert any("brute force" in t and "/auth/login" in t for t in titles)
        assert any(t.startswith("Insecure direct object reference") for t in titles)
        assert any("XSS" in t for t in titles) and any("SQL injection" in t for t in titles)
        assert any("User.password_hash" in t for t in titles)
        assert any("Unencrypted traffic API -> Mailer" in t for t in titles)
        assert not any("Unencrypted traffic Customer" in t for t in titles)  # HTTPS recorded
        again = await call(c, "threat_model_generate", project=slug)
        assert again["created"] == [] and again["already_present"] == len(gen["created"])
        first = gen["created"][0]["key"]
        assert "needs a mitigation" in await fails(
            c, "threat_update", project=slug, key=first, status="mitigated"
        )

        res = await call(c, "lifecycle_gates", project=slug)
        assert "threat-model" in failing(res["next_gate"])
        for t in await call(c, "threat_list", project=slug, status="open", min_score=12):
            await call(
                c,
                "threat_update",
                project=slug,
                key=t["key"],
                status="mitigating",
                mitigation="Planned: " + t["description"].removeprefix("Suggested mitigation: "),
            )
        assert await call(c, "threat_list", project=slug, status="open", min_score=12) == []
        manual = await call(
            c,
            "threat_add",
            project=slug,
            category="repudiation",
            title="Staff deny refunds",
            likelihood=2,
            impact=3,
            mitigation="Audit log on refunds",
        )
        assert manual["status"] == "mitigating" and manual["score"] == 6

        # ---- NFRs ---------------------------------------------------------------------
        nfr = await call(c, "nfr_checklist", project=slug)
        assert nfr["unaddressed_must"] == [keys["perf"]]
        perf_item = next(i for i in nfr["items"] if i["requirement"] == keys["perf"])
        assert any("Pagination" in m for m in perf_item["suggested_measures"])
        assert "not a non-functional" in await fails(
            c, "nfr_address", project=slug, key=keys["orders"], measures=["x"]
        )
        await call(
            c,
            "nfr_address",
            project=slug,
            key=keys["perf"],
            measures=["Index orders(customer_id, status)", "Max page size 200"],
        )

        # ---- review, document, gate --------------------------------------------------
        review = await call(c, "design_review", project=slug)
        assert review["ready"], [f for f in review["findings"] if f["severity"] == "error"]
        assert review["questions_for_reviewers"]
        doc = await call(c, "architecture_document", project=slug)
        arch = (root / "docs/architecture/README.md").read_text(encoding="utf-8")
        assert "```mermaid\nflowchart LR" in arch and "erDiagram" in arch and "/api/v1/orders" in arch
        assert "Index orders(customer_id, status)" in arch
        assert (root / "docs/security/threat-model.md").is_file() and doc["review_ready"]

        res = await call(c, "lifecycle_advance", project=slug, to_phase="implementation")
        assert failing(res) == {"ux-designed", "sprint-planned"}

        # ---- UX: a persona and a screen they can use --------------------------------------
        await call(c, "ux_personas_define", project=slug, personas=[{"name": "shopper", "role": "customer"}])
        out = await call(
            c,
            "ux_screens_define",
            project=slug,
            screens=[{"name": "my_orders", "type": "list", "entity": "Order"}],
        )
        assert out["review"]["valid"], out["review"]["issues"]
        assert (root / "docs/ux/README.md").is_file() and (root / "docs/ux/wireframes.html").is_file()

        res = await call(c, "lifecycle_advance", project=slug, to_phase="implementation")
        assert failing(res) == {"sprint-planned"}
        await call(
            c,
            "sprint_create",
            project=slug,
            name="Sprint 1",
            start_date="2027-01-04",
            end_date="2027-01-15",
            capacity_points=20,
        )
        res = await call(c, "lifecycle_advance", project=slug, to_phase="implementation")
        assert res["advanced"] and res["phase"] == "implementation" and not res.get("overridden")

        # ---- resources ------------------------------------------------------------------
        oa = await c.read_resource(f"sdlc://projects/{slug}/openapi")
        assert '"openapi": "3.1.0"' in oa.contents[0].text
        er = await c.read_resource(f"sdlc://projects/{slug}/erd")
        assert er.contents[0].text.startswith("erDiagram")
        one = await c.read_resource(f"sdlc://projects/{slug}/adr/0002")
        assert "PostgreSQL 16" in one.contents[0].text
        th = await c.read_resource(f"sdlc://projects/{slug}/threats")
        assert "THREAT-001" in th.contents[0].text


async def test_design_tools_listed(app: App) -> None:
    async with Client(app.server) as c:
        tools = {t.name for t in (await c.list_tools()).tools}
        assert {
            "adr_create",
            "component_add",
            "data_model_define",
            "api_crud_design",
            "api_validate",
            "threat_model_generate",
            "design_review",
            "architecture_document",
            "nfr_address",
        } <= tools
        prompts = {p.name for p in (await c.list_prompts()).prompts}
        assert {
            "design_architecture",
            "write_adr",
            "design_data_model",
            "design_api",
            "design_ux",
            "design_review",
        } <= prompts
        listing = {t["name"]: t["status"] for t in await call(c, "toolsets_list")}
        assert listing["architecture"] == "available" and listing["security"] == "available"
