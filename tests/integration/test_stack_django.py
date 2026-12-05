"""The Django + DRF stack pack (presets django-react-postgres and django-postgres-api).

The fast test generates the backend from the same design as the FastAPI tests and checks it statically:
files, contract strings, and that every pack-aware tool (compose, Helm, CI, e2e starter, migration review)
uses Django commands. ``test_django_backend_works_end_to_end`` installs from PyPI, migrates, runs the
generated suite, the quality tools and the live-vs-design OpenAPI check (``SDLC_SLOW_TESTS=1``).
``test_django_deploys_with_compose`` also needs a running Docker engine.
"""

from __future__ import annotations

import json
import os
import py_compile
import re

import pytest
import yaml
from mcp import Client

from sdlc_forge.app import App

from .test_phase3_backend import ENTITIES, call, fails
from .test_phase6_delivery import _docker_running


async def _design(c: Client, preset: str = "django-react-postgres") -> str:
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


async def test_django_backend_generated_from_design(app: App) -> None:
    async with Client(app.server) as c:
        presets = (await call(c, "stack_presets_list"))["presets"]
        assert presets["django-postgres-api"]["backend"]["framework"] == "django"
        slug = await _design(c)
        root = app.workspace.project_dir(slug)
        be = root / "backend"

        sc = await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        assert "require authentication" in sc["generate_skipped"]
        assert (be / "manage.py").is_file() and not (be / "alembic.ini").exists()
        assert "DATABASE_URL=sqlite:///./dev.db" in (be / ".env").read_text(encoding="utf-8")

        gen = (await call(c, "backend_add_auth", project=slug))["generate"]
        assert gen["framework"] == "django"
        assert gen["endpoints"]["crud"]["Order"] == ["list", "create", "get", "update", "delete"]
        assert set(gen["endpoints"]["auth"]) == {"auth_register", "auth_login", "auth_refresh", "auth_me"}
        assert gen["endpoints"]["custom_stubs"] == ["POST /api/v1/orders/{order_id}/pay"]
        assert "app/api/v1/custom.py" in gen["note"]

        for path in be.rglob("*.py"):
            if ".venv" not in path.parts:
                py_compile.compile(str(path), doraise=True)

        model = (be / "app/models/order.py").read_text(encoding="utf-8")
        assert "db_table = 'orders'" in model and "SoftDeleteMixin" in model
        assert "ForeignKey('User', on_delete=models.CASCADE" in model
        assert "ForeignKey('Product', on_delete=models.PROTECT" in model  # the default: restrict
        tag = (be / "app/models/tag.py").read_text(encoding="utf-8")
        assert "models.UUIDField(primary_key=True" in tag
        assert "ManyToManyField('Product', db_table='tags_products'" in tag
        views = (be / "app/api/v1/products.py").read_text(encoding="utf-8")
        assert re.search(r"@router\.post\('/api/v1/products',.*roles=\('staff',\)", views)
        assert "operation_id='list_products'" in views
        custom = (be / "app/api/v1/custom.py").read_text(encoding="utf-8")
        assert "NotImplementedYetError" in custom and "post_orders_by_order_id_pay" in custom
        settings = (be / "app/settings.py").read_text(encoding="utf-8")
        assert "drf_spectacular" in settings and "SECRET_KEY" in settings
        assert (be / "tests/api/test_orders.py").is_file() and (be / "tests/test_auth.py").is_file()
        # Record ownership: orders belong to their customer; staff see every order.
        assert gen["ownership"] == {"Order": {"owner_column": "customer_id", "bypass_roles": ["staff"]}}
        ownership = (be / "app/core/ownership.py").read_text(encoding="utf-8")
        assert "'Order': OwnerRule(column='customer_id', bypass_roles=frozenset({'staff'}))" in ownership
        order_views = (be / "app/api/v1/orders.py").read_text(encoding="utf-8")
        assert "OrderService(current_user(request))" in order_views
        order_tests = (be / "tests/api/test_orders.py").read_text(encoding="utf-8")
        assert "def test_order_records_of_other_users_are_hidden" in order_tests
        assert "other.refresh_from_db()" in order_tests and "db.refresh" not in order_tests
        assert "def test_order_privileged_role_sees_every_record" in order_tests

        # Regeneration is stable and keeps the user's custom code.
        again = await call(c, "backend_generate", project=slug)
        assert again["updated"] == [] and again["conflicts"] == []
        custom_path = be / "app/api/v1/custom.py"
        custom_path.write_text(custom.replace("raise NotImplementedYetError", "raise ValueError"), "utf-8")
        await call(c, "backend_generate", project=slug)
        assert "raise ValueError" in custom_path.read_text(encoding="utf-8")

        # Every pack-aware tool uses Django's commands.
        await call(c, "frontend_scaffold", project=slug)
        starter = (root / "frontend/e2e/start-backend.mjs").read_text(encoding="utf-8")
        assert '["manage.py", "migrate", "--noinput"]' in starter and "`127.0.0.1:${port}`" in starter
        assert "alembic" not in starter

        await call(c, "compose_generate", project=slug)
        compose = yaml.safe_load((root / "deploy/compose.yaml").read_text(encoding="utf-8"))
        assert compose["services"]["migrate"]["command"] == ["python", "manage.py", "migrate", "--noinput"]
        helm = await call(c, "k8s_manifests_generate", project=slug, host="shop.example.com")
        job = next((root / helm["chart"] / "templates").glob("*migrat*.yaml")).read_text(encoding="utf-8")
        assert json.dumps(["python", "manage.py", "migrate", "--noinput"]) in job or "manage.py" in job
        assert "alembic" not in job
        await call(c, "ci_generate", project=slug)
        ci = (root / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        assert "python manage.py migrate --noinput" in ci and "alembic" not in ci

        # The migration tools speak Django; review is static.
        assert "no migrations" in (await fails(c, "db_migration_review", project=slug)).lower()


@pytest.mark.skipif(
    not os.environ.get("SDLC_SLOW_TESTS"), reason="set SDLC_SLOW_TESTS=1 (installs from PyPI)"
)
async def test_django_backend_works_end_to_end(app: App) -> None:
    async with Client(app.server, read_timeout_seconds=2400) as c:
        slug = await _design(c, "django-postgres-api")
        await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        await call(c, "backend_add_auth", project=slug)
        assert (await call(c, "backend_install", project=slug))["ok"]
        mig = await call(c, "db_migration_create", project=slug, message="initial schema")
        assert mig["ok"] and mig["review"]["safe"] and mig["revision"] == "0001_initial_schema"
        status = (await call(c, "db_migrate", project=slug))["status"]
        assert status["up_to_date"] and status["current"] == "0001_initial_schema"
        res = await call(c, "backend_test", project=slug)
        assert res["ok"], res.get("results", {}).get("failures")
        assert res["results"]["failed"] == 0 and res["results"]["total"] >= 40
        assert res["coverage_percent"] >= 80
        check = await call(c, "backend_openapi_check", project=slug)
        assert check["in_sync"], check
        lint = await call(c, "quality_lint", project=slug)
        assert lint["backend"]["errors"] == 0 and lint["backend"]["problems"] == 0, lint
        assert (await call(c, "quality_typecheck", project=slug))["backend"]["ok"]
        assert (await call(c, "sast_scan", project=slug))["ok"]
        # on its own port so a busy 8765 on the host does not matter
        started = await call(c, "backend_run", project=slug, port=18766)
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
        assert mig2["review"]["destructive"]
        gate = await call(c, "db_migrate", project=slug)
        assert gate["status"] == "confirmation_required" and "destructive" in gate["summary"]
        done = await call(c, "db_migrate", project=slug, confirm_token=gate["confirm_token"])
        assert done["ok"] and done["backup"] and done["status"]["current"] == "0002_drop_order_note"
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
async def test_django_deploys_with_compose(app: App) -> None:
    async with Client(app.server, read_timeout_seconds=3600) as c:
        slug = await _design(c)
        await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        await call(c, "backend_add_auth", project=slug)
        assert (await call(c, "backend_install", project=slug))["ok"]
        assert (await call(c, "db_migration_create", project=slug, message="initial schema"))["ok"]
        await call(c, "frontend_scaffold", project=slug)
        assert (await call(c, "frontend_install", project=slug))["ok"]
        await call(c, "compose_generate", project=slug)
        env, port = "staging", "18083"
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
