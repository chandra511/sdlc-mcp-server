"""The Express + TypeScript + Knex stack pack (presets express-react-postgres and express-postgres-api).

The fast test generates the backend from the same design as the FastAPI and Django tests and checks it
statically: files, contract strings, and that every pack-aware tool (compose, Helm, CI, e2e starter,
migration review, route scan) uses the Node toolchain. ``test_express_backend_works_end_to_end`` installs
from npm, migrates, runs the generated vitest suite, the quality tools and the live-vs-design OpenAPI check
(``SDLC_SLOW_TESTS=1``). ``test_express_deploys_with_compose`` also needs a running Docker engine.
"""

from __future__ import annotations

import json
import os
import re
import shutil

import pytest
import yaml
from mcp import Client

from sdlc_forge.app import App
from sdlc_forge.services import migration_review
from sdlc_forge.services.packs import pack_for_framework

from .test_phase3_backend import ENTITIES, call, fails
from .test_phase6_delivery import _docker_running

TSX = "node_modules/tsx/dist/cli.mjs"


async def _design(c: Client, preset: str = "express-react-postgres") -> str:
    slug = (await call(c, "project_create", name="Bakery", init_git=False, stack_preset=preset))["slug"]
    await call(c, "data_model_define", project=slug, entities=ENTITIES)
    await call(c, "api_crud_design", project=slug, entity="Order")
    await call(
        c, "api_crud_design", project=slug, entity="Product", operations=["list", "get"], auth_required=False
    )
    await call(
        c, "api_crud_design", project=slug, entity="Product", operations=["create", "delete"], roles=["staff"]
    )
    await call(c, "api_crud_design", project=slug, entity="Tag")
    await call(
        c,
        "api_design",
        project=slug,
        endpoints=[
            {
                "method": "POST",
                "path": "/api/v1/orders/{order_id}/pay",
                "summary": "Pay",
                "response": "Order.read",
            }
        ],
    )
    return slug


async def test_express_backend_generated_from_design(app: App) -> None:
    async with Client(app.server) as c:
        presets = (await call(c, "stack_presets_list"))["presets"]
        assert presets["express-postgres-api"]["backend"]["framework"] == "express"
        assert presets["express-react-postgres"]["frontend"]["framework"] == "react"
        slug = await _design(c)
        root = app.workspace.project_dir(slug)
        be = root / "backend"

        sc = await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        assert "require authentication" in sc["generate_skipped"]
        assert (be / "package.json").is_file() and not (be / "pyproject.toml").exists()
        assert "DATABASE_URL=sqlite:///./dev.db" in (be / ".env").read_text(encoding="utf-8")

        gen = (await call(c, "backend_add_auth", project=slug))["generate"]
        assert gen["framework"] == "express"
        assert gen["endpoints"]["crud"]["Order"] == ["list", "create", "get", "update", "delete"]
        assert set(gen["endpoints"]["auth"]) == {"auth_register", "auth_login", "auth_refresh", "auth_me"}
        assert gen["endpoints"]["custom_stubs"] == ["POST /api/v1/orders/{order_id}/pay"]
        assert "src/api/v1/custom.ts" in gen["note"]
        assert gen["ownership"] == {"Order": {"owner_column": "customer_id", "bypass_roles": ["staff"]}}

        package = json.loads((be / "package.json").read_text(encoding="utf-8"))
        for dep in ("express", "knex", "pg", "zod", "jose", "@node-rs/argon2", "prom-client", "pino"):
            assert dep in package["dependencies"], dep
        assert "better-sqlite3" in package["devDependencies"] and "vitest" in package["devDependencies"]

        # The schema is data: parents first, join tables last, uuid and decimal columns, FK actions.
        schema = json.loads((be / "src/db/schema.json").read_text(encoding="utf-8"))
        names = [t["name"] for t in schema["tables"]]
        assert names.index("users") < names.index("orders") and names[-1] == "tags_products"
        orders = next(t for t in schema["tables"] if t["name"] == "orders")
        customer = next(col for col in orders["columns"] if col["name"] == "customer_id")
        assert customer["references"] == {"table": "users", "column": "id", "onDelete": "CASCADE"}
        product = next(col for col in orders["columns"] if col["name"] == "product_id")
        assert product["references"]["onDelete"] == "RESTRICT"  # the default: restrict
        assert any(col["name"] == "deleted_at" for col in orders["columns"])
        tags = next(t for t in schema["tables"] if t["name"] == "tags")
        assert tags["columns"][0] == {"name": "id", "type": "uuid", "primary": True}
        assert next(t for t in schema["tables"] if t["name"] == "tags_products")["primary"] == [
            "tag_id",
            "product_id",
        ]

        model = (be / "src/models/order.ts").read_text(encoding="utf-8")
        assert 'named(\n  "OrderCreate",\n  z.strictObject({' in model
        assert "softDelete: true" in model and 'status: z.enum(["new", "paid"]).optional(),' in model
        user_model = (be / "src/models/user.ts").read_text(encoding="utf-8")
        assert "password: z.string().max(128)," in user_model and 'hidden: ["password_hash"]' in user_model
        products = (be / "src/api/v1/products.ts").read_text(encoding="utf-8")
        assert re.search(r'router\.post\(\s*"/api/v1/products",\s*\{[^}]*roles: \["staff"\]', products)
        assert 'operationId: "list_products"' in products
        orders_routes = (be / "src/api/v1/orders.ts").read_text(encoding="utf-8")
        assert "new OrderService(user)" in orders_routes and 'param("order_id")' in orders_routes
        custom = (be / "src/api/v1/custom.ts").read_text(encoding="utf-8")
        assert "NotImplementedYetError" in custom and 'operationId: "post_orders_by_order_id_pay"' in custom
        assert "// sdlc-forge:begin imports" in custom
        ownership = (be / "src/core/ownership.ts").read_text(encoding="utf-8")
        assert 'Order: { column: "customer_id", bypassRoles: ["staff"] },' in ownership
        order_tests = (be / "tests/api/orders.test.ts").read_text(encoding="utf-8")
        assert 'it("test_order_records_of_other_users_are_hidden"' in order_tests
        assert 'it("test_order_privileged_role_sees_every_record"' in order_tests
        assert 'it("test_order_cannot_be_given_to_another_user"' in order_tests
        tag_tests = (be / "tests/api/tags.test.ts").read_text(encoding="utf-8")
        assert 'it("test_tag_product_ids_link_records"' in tag_tests
        assert (be / "tests/auth.test.ts").is_file() and (be / "src/seed.ts").is_file()
        assert (be / "migrations/.gitkeep").is_file()

        # Regeneration is stable and keeps the user's custom code.
        again = await call(c, "backend_generate", project=slug)
        assert again["updated"] == [] and again["conflicts"] == []
        custom_path = be / "src/api/v1/custom.ts"
        custom_path.write_text(custom.replace("throw new NotImplementedYetError", "throw new Error"), "utf-8")
        await call(c, "api_design", project=slug, endpoints=[{"method": "GET", "path": "/api/v1/stats"}])
        regen = await call(c, "backend_generate", project=slug)
        assert regen["custom"]["stubs_added"] == ["get_stats"]
        kept = custom_path.read_text(encoding="utf-8")
        assert "throw new Error(" in kept and 'operationId: "get_stats"' in kept
        assert "\n\n\n" not in kept  # one blank line between stubs (Prettier's style)

        # The static route scan sees the TypeScript routes, so api_drift works.
        drift = (await call(c, "api_validate", project=slug))["drift"]
        assert drift["status"] == "in-sync", drift

        # Every pack-aware tool uses the Node toolchain.
        await call(c, "frontend_scaffold", project=slug)
        starter = (root / "frontend/e2e/start-backend.mjs").read_text(encoding="utf-8")
        assert f'["{TSX}", "src/db/cli.ts", "up", "--schema-if-empty"]' in starter
        assert "process.execPath" in starter and "alembic" not in starter

        await call(c, "compose_generate", project=slug)
        compose = yaml.safe_load((root / "deploy/compose.yaml").read_text(encoding="utf-8"))
        assert compose["services"]["migrate"]["command"] == ["node", "dist/db/cli.js", "up"]
        helm = await call(c, "k8s_manifests_generate", project=slug, host="shop.example.com")
        job = next((root / helm["chart"] / "templates").glob("*migrat*.yaml")).read_text(encoding="utf-8")
        assert "dist/db/cli.js" in job and "alembic" not in job
        await call(c, "ci_generate", project=slug)
        ci = (root / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        assert "npx tsx src/db/cli.ts up" in ci and "actions/setup-node" in ci and "alembic" not in ci

        # The migration tools speak Knex; review is static.
        assert "no migrations" in (await fails(c, "db_migration_review", project=slug)).lower()


def test_knex_migration_review() -> None:
    source = """// Migration: drop order note
export async function up(knex) {
  await knex.schema.createTable("things", (t) => {
    t.increments("id");
    t.string("label", 40).notNullable();
  });
  await knex.schema.alterTable("orders", (t) => {
    t.dropColumn("note");
  });
  await knex.schema.alterTable("orders", (t) => {
    t.integer("rank").notNullable();
  });
  await knex.schema.alterTable("orders", (t) => {
    t.integer("seen").notNullable().defaultTo(0);
  });
  await knex.schema.alterTable("orders", (t) => {
    t.string("status", 20).notNullable().alter();
  });
  await knex.schema.dropTable("legacy");
}

export async function down(knex) {
  await knex.schema.dropTable("things");
}
"""
    review = migration_review.review_knex_source(source, "migrations/0002_drop_order_note.mjs")
    assert review["revision"] == "0002_drop_order_note"
    rules = [f["rule"] for f in review["findings"]]
    assert rules == ["drop-column", "add-not-null-without-default", "alter-field", "drop-table"]
    assert review["destructive"] and not review["safe"]
    safe = migration_review.review_knex_source(source.split("  await knex.schema.alterTable")[0] + "}\n")
    assert safe["safe"] and safe["operations"] == 1


def test_express_pack_toolchain() -> None:
    pack = pack_for_framework("express")
    assert pack.ecosystem == "npm" and pack.script_suffix == ".mjs"
    assert pack.lint_tool(fix=False).format == "eslint-json"
    assert pack.sast_tool().format == "eslint-security-json"
    assert pack.audit_tool().command.program == "npm"
    assert pack.typecheck_tool().format == "tsc-text"
    assert pack.parse_status(
        ['noise\n{"current":"0001_a","heads":["0002_b"],"applied":[],"pending":[]}']
    ) == (
        "0001_a",
        ["0002_b"],
    )
    assert pack.mig_create("sqlite:///./dev.db", "Initial schema!", True).args[-1] == "initial_schema"
    assert pack.no_changes("No changes detected")
    assert re.search(pack.route_scan[1], 'router.get(\n  "/api/v1/orders",')
    assert pack.format_summary(
        "Checking formatting...\n[warn] src/app.ts\n[warn] Code style issues", check=True
    ) == (
        1,
        ["src/app.ts"],
    )


@pytest.mark.skipif(
    not os.environ.get("SDLC_SLOW_TESTS") or shutil.which("npm") is None,
    reason="set SDLC_SLOW_TESTS=1 (installs from npm)",
)
async def test_express_backend_works_end_to_end(app: App) -> None:
    async with Client(app.server, read_timeout_seconds=2400) as c:
        slug = await _design(c, "express-postgres-api")
        await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        await call(c, "backend_add_auth", project=slug)
        assert (await call(c, "backend_install", project=slug))["ok"]
        mig = await call(c, "db_migration_create", project=slug, message="initial schema")
        assert mig["ok"] and mig["review"]["safe"] and mig["revision"] == "0001_initial_schema", mig
        status = (await call(c, "db_migrate", project=slug))["status"]
        assert status["up_to_date"] and status["current"] == "0001_initial_schema", status
        res = await call(c, "backend_test", project=slug)
        assert res["ok"], res.get("results", {}).get("failures") or res
        assert res["results"]["failed"] == 0 and res["results"]["total"] >= 50
        assert res["coverage_percent"] >= 80
        check = await call(c, "backend_openapi_check", project=slug)
        assert check["in_sync"], {k: v for k, v in check.items() if v}
        lint = await call(c, "quality_lint", project=slug)
        assert lint["backend"]["errors"] == 0 and lint["backend"]["problems"] == 0, lint
        assert (await call(c, "quality_typecheck", project=slug))["backend"]["ok"]
        fmt = await call(c, "quality_format", project=slug, check=True)
        assert fmt["ok"] and fmt["would_reformat"] == [], fmt
        assert (await call(c, "sast_scan", project=slug))["ok"]
        seeded = await call(c, "db_seed", project=slug, count=3)
        assert seeded["ok"], seeded
        rows = await call(c, "db_query", project=slug, sql="select count(*) as n from products")
        assert rows["rows"] == [[3]], rows
        # the real Node server (tsx), on its own port so a busy 8765 on the host does not matter
        started = await call(c, "backend_run", project=slug, port=18765)
        assert started["healthy"], started
        try:
            assert (await call(c, "smoke_test", project=slug))["ok"]
        finally:
            await call(c, "backend_stop", project=slug)

        # A destructive change is caught by review and needs confirmation to apply; then it rolls back.
        await call(
            c,
            "data_model_define",
            project=slug,
            entities=[{**ENTITIES[2], "fields": [f for f in ENTITIES[2]["fields"] if f["name"] != "note"]}],
        )
        await call(c, "backend_generate", project=slug)
        mig2 = await call(c, "db_migration_create", project=slug, message="drop order note")
        assert mig2["review"]["destructive"], mig2
        gate = await call(c, "db_migrate", project=slug)
        assert gate["status"] == "confirmation_required" and "destructive" in gate["summary"]
        done = await call(c, "db_migrate", project=slug, confirm_token=gate["confirm_token"])
        assert done["ok"] and done["backup"] and done["status"]["current"] == "0002_drop_order_note", done
        down = await call(c, "db_downgrade", project=slug, target="-1")
        if down.get("status") == "confirmation_required":
            down = await call(
                c, "db_downgrade", project=slug, target="-1", confirm_token=down["confirm_token"]
            )
        assert down["ok"] and down["status"]["current"] == "0001_initial_schema", down


@pytest.mark.skipif(
    not (os.environ.get("SDLC_SLOW_TESTS") and _docker_running()),
    reason="needs SDLC_SLOW_TESTS=1 and a running Docker engine",
)
async def test_express_deploys_with_compose(app: App) -> None:
    async with Client(app.server, read_timeout_seconds=3600) as c:
        slug = await _design(c)
        await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        await call(c, "backend_add_auth", project=slug)
        assert (await call(c, "backend_install", project=slug))["ok"]
        assert (await call(c, "db_migration_create", project=slug, message="initial schema"))["ok"]
        await call(c, "frontend_scaffold", project=slug)
        assert (await call(c, "frontend_install", project=slug))["ok"]
        await call(c, "compose_generate", project=slug)
        env, port = "staging", "18084"
        await call(c, "config_set", project=slug, env=env, key="PUBLIC_PORT", value=port)
        await call(c, "secrets_bootstrap", project=slug, env=env)

        async def down() -> None:
            g = await call(c, "env_down", project=slug, env=env, remove_volumes=True)
            if g.get("status") == "confirmation_required":
                await call(
                    c,
                    "env_down",
                    project=slug,
                    env=env,
                    remove_volumes=True,
                    confirm_token=g["confirm_token"],
                )

        await down()
        try:
            dep = await call(c, "deploy", project=slug, env=env)
            assert dep["ok"], dep
            health = await call(c, "env_health", project=slug, env=env)
            assert health["healthy"], health
            smoke = await call(c, "smoke_test", project=slug, base_url=f"http://127.0.0.1:{port}")
            assert smoke["ok"], smoke
        finally:
            await down()
