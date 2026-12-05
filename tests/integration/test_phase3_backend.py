"""Phase 3: backend and database code generation.

The fast tests generate code and check it statically. ``test_generated_backend_works_end_to_end`` installs the
generated backend's dependencies from PyPI, migrates, runs its own test suite and compares the live API with
the design. It takes about a minute; run it with ``SDLC_SLOW_TESTS=1``.
"""

from __future__ import annotations

import os
import py_compile
from typing import Any

import pytest
from mcp import Client

from sdlc_forge.app import App


async def call(c: Client, tool: str, **args: Any) -> Any:
    res = await c.call_tool(tool, args)
    assert not res.is_error, f"{tool} failed: {res.content[0].text if res.content else res}"
    sc = res.structured_content
    return sc["result"] if isinstance(sc, dict) and set(sc) == {"result"} else sc


async def fails(c: Client, tool: str, **args: Any) -> str:
    res = await c.call_tool(tool, args)
    assert res.is_error, f"{tool} unexpectedly succeeded"
    return res.content[0].text


ENTITIES = [
    {
        "name": "User",
        "fields": [
            {"name": "email", "type": "email", "unique": True},
            {"name": "password_hash", "type": "string", "max_length": 255},
            {"name": "full_name", "type": "string", "max_length": 120},
            {"name": "role", "type": "enum", "enum_values": ["customer", "staff"], "default": "customer"},
        ],
    },
    {
        "name": "Product",
        "fields": [
            {"name": "name", "type": "string", "max_length": 120, "unique": True},
            {"name": "price", "type": "decimal", "precision": 10, "scale": 2},
        ],
    },
    {
        "name": "Order",
        "soft_delete": True,
        "fields": [
            {"name": "status", "type": "enum", "enum_values": ["new", "paid"], "default": "new"},
            {"name": "quantity", "type": "integer"},
            {"name": "note", "type": "text", "nullable": True},
        ],
        "relations": [
            {"name": "customer", "target": "User", "on_delete": "cascade"},
            {"name": "product", "target": "Product"},
        ],
    },
    {
        "name": "Tag",
        "id_type": "uuid",
        "fields": [{"name": "label", "type": "string", "max_length": 40}],
        "relations": [{"name": "products", "target": "Product", "kind": "many_to_many"}],
    },
]


async def _design(c: Client) -> str:
    slug = (await call(c, "project_create", name="Bakery", init_git=False))["slug"]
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


async def test_generate_backend_from_design(app: App) -> None:
    async with Client(app.server) as c:
        slug = await _design(c)
        root = app.workspace.project_dir(slug) / "backend"
        assert "backend_scaffold" in await fails(c, "backend_generate", project=slug)

        sc = await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        assert "require authentication" in sc["generate_skipped"]
        assert (root / ".env").is_file() and "DATABASE_URL=sqlite:///./dev.db" in (root / ".env").read_text()
        assert "backend_add_auth" in await fails(c, "backend_generate", project=slug)

        auth = await call(c, "backend_add_auth", project=slug)
        assert "added User.is_active" in auth["data_model_changes"]
        gen = auth["generate"]
        assert gen["endpoints"]["crud"]["Order"] == ["list", "create", "get", "update", "delete"]
        assert set(gen["endpoints"]["auth"]) == {"auth_register", "auth_login", "auth_refresh", "auth_me"}
        assert gen["endpoints"]["custom_stubs"] == ["POST /api/v1/orders/{order_id}/pay"]
        assert "SECRET_KEY=" in (root / ".env").read_text()

        for f in root.rglob("*.py"):
            py_compile.compile(str(f), doraise=True)
        model = (root / "app/models/order.py").read_text()
        assert "class Order(TimestampMixin, SoftDeleteMixin, Base):" in model
        assert "ForeignKey('users.id', ondelete='CASCADE')" in model
        assert "Enum('new', 'paid', name='orders_status'" in model
        tag = (root / "app/models/tag.py").read_text()
        assert "mapped_column(Uuid, primary_key=True, default=uuid.uuid4)" in tag
        assert "secondary='tags_products'" in tag
        schemas = (root / "app/schemas/user.py").read_text()
        assert "password: str = Field(min_length=8" in schemas
        read_part = schemas.split("class UserRead")[1]
        assert "password" not in read_part
        router = (root / "app/api/v1/products.py").read_text()
        assert "dependencies=[Depends(require_roles('staff'))]" in router
        # integer ids are bounded to PostgreSQL INTEGER (a huge id is a 422, not a 500); uuid ids stay uuid
        assert "def get_product(product_id: IntId," in router
        assert "IntId" in router.split("from app.api.deps import")[1].split("\n")[0]
        deps = (root / "app/api/deps.py").read_text()
        assert "IntId = Annotated[int, Path(ge=1, le=2_147_483_647)]" in deps
        assert "tag_id: uuid.UUID" in (root / "app/api/v1/tags.py").read_text()
        assert (
            "operation_id='list_products'" in router
            and "get_current_user"
            not in router.split("def list_products")[0].split("@router.get('/api/v1/products'")[1]
        )
        tests = (root / "tests/api/test_products.py").read_text()
        assert "forbidden_without_role" in tests and "headers_for(role='customer')" in tests
        # Record ownership: Order.customer -> User makes the customer the owner; 'staff' (a role the design
        # grants extra rights to) sees every order.
        assert gen["ownership"] == {"Order": {"owner_column": "customer_id", "bypass_roles": ["staff"]}}
        ownership = (root / "app/core/ownership.py").read_text()
        assert "'Order': OwnerRule(column='customer_id', bypass_roles=frozenset({'staff'}))" in ownership
        orders = (root / "app/api/v1/orders.py").read_text()
        assert "def delete_order(order_id: IntId, db: DbSession, user: CurrentUser)" in orders
        assert "OrderService(db, user).delete(order_id)" in orders
        assert "OwnerRule" in (root / "app/services/base.py").read_text()
        order_tests = (root / "tests/api/test_orders.py").read_text()
        for name in (
            "test_order_records_of_other_users_are_hidden",
            "test_order_cannot_be_given_to_another_user",
            "test_order_privileged_role_sees_every_record",
        ):
            assert f"def {name}(" in order_tests
        assert "make_order(db, customer_id=me.id)" in order_tests
        # Many-to-many links are id lists in the API.
        assert "__many_to_many__: ClassVar[dict[str, str]] = {'product_ids': 'products'}" in tag
        tag_schema = (root / "app/schemas/tag.py").read_text()
        assert "product_ids: list[int] = Field(default_factory=list" in tag_schema
        assert "product_ids: list[int] | None = Field(default=None" in tag_schema
        assert "def test_tag_product_ids_link_records(" in (root / "tests/api/test_tags.py").read_text()
        # Login lockout: in memory by default, Redis when REDIS_URL is set.
        security = (root / "app/core/security.py").read_text()
        assert (
            "class RedisLoginThrottle" in security
            and "build_login_throttle(get_settings().redis_url)" in security
        )
        assert "redis_url: str | None = None" in (root / "app/core/config.py").read_text()
        assert '"redis>=5.0"' in (root / "pyproject.toml").read_text()
        assert "def test_redis_lockout_backend(" in (root / "tests/test_auth.py").read_text()
        custom = (root / "app/api/v1/custom.py").read_text()
        assert "def post_orders_by_order_id_pay(order_id: int" in custom and "status_code=501" in custom
        assert "from app.schemas.order import OrderRead" in custom

        # Regeneration is idempotent; services are never overwritten; edits are protected.
        again = await call(c, "backend_generate", project=slug)
        assert again["created"] == [] and again["updated"] == [] and again["conflicts"] == []
        svc = root / "app/services/order.py"
        svc.write_text(svc.read_text() + "\n# my business rule\n")
        router_file = root / "app/api/v1/orders.py"
        router_file.write_text(router_file.read_text() + "\n# hand edit\n")
        await call(
            c,
            "data_model_define",
            project=slug,
            entities=[
                {
                    **ENTITIES[2],
                    "fields": [
                        *ENTITIES[2]["fields"],
                        {"name": "pickup_on", "type": "date", "nullable": True},
                    ],
                }
            ],
        )
        regen = await call(c, "backend_generate", project=slug)
        assert "backend/app/models/order.py" in regen["updated"]
        assert regen["conflicts"] == ["backend/app/api/v1/orders.py"]
        assert "# my business rule" in svc.read_text() and "# hand edit" in router_file.read_text()
        assert "pickup_on" in (root / "app/schemas/order.py").read_text()

        # A newly designed custom endpoint is appended without touching the existing stub body.
        custom_path = root / "app/api/v1/custom.py"
        custom_path.write_text(
            custom_path.read_text().replace(
                "raise HTTPException(status_code=501, detail='Not implemented yet: Pay')",
                "return {'paid': True}",
            )
        )
        await call(
            c,
            "api_design",
            project=slug,
            endpoints=[
                {
                    "method": "POST",
                    "path": "/api/v1/orders/{order_id}/cancel",
                    "summary": "Cancel",
                    "response": "Order.read",
                }
            ],
        )
        regen = await call(c, "backend_generate", project=slug, force=True)
        assert regen["custom"]["stubs_added"] == ["post_orders_by_order_id_cancel"]
        text = custom_path.read_text()
        assert "return {'paid': True}" in text and "def post_orders_by_order_id_cancel" in text

        # Roles must exist on User.role.
        await call(
            c,
            "api_design",
            project=slug,
            endpoints=[
                {
                    "method": "DELETE",
                    "path": "/api/v1/tags/{tag_id}",
                    "summary": "Delete tag",
                    "roles": ["admin"],
                }
            ],
        )
        assert "not values of User.role" in await fails(c, "backend_generate", project=slug)


async def test_database_tools_guard_rails(app: App) -> None:
    async with Client(app.server) as c:
        slug = await _design(c)
        await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        assert "backend_install" in await fails(c, "db_migration_status", project=slug)
        assert "read-only" in await fails(c, "db_query", project=slug, sql="DROP TABLE users")
        assert "read-only" in await fails(c, "db_query", project=slug, sql="SELECT 1; DELETE FROM users")
        assert "write keyword" in await fails(
            c, "db_query", project=slug, sql="WITH x AS (DELETE FROM users RETURNING *) SELECT * FROM x"
        )
        first = await call(c, "db_downgrade", project=slug, target="base")
        assert first["status"] == "confirmation_required"
        assert "only for the dev" in await fails(c, "db_seed", project=slug, env="prod")
        assert "Phase 7" in await fails(c, "db_migration_status", project=slug, env="staging")
        assert "no migrations" in await fails(c, "db_migration_review", project=slug)


@pytest.mark.skipif(
    not os.environ.get("SDLC_SLOW_TESTS"), reason="set SDLC_SLOW_TESTS=1 (installs from PyPI)"
)
async def test_generated_backend_works_end_to_end(app: App) -> None:
    async with Client(app.server, read_timeout_seconds=2400) as c:
        slug = await _design(c)
        await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        await call(c, "backend_add_auth", project=slug)
        assert (await call(c, "backend_install", project=slug))["ok"]
        mig = await call(c, "db_migration_create", project=slug, message="initial schema")
        assert mig["ok"] and mig["review"]["safe"]
        assert (await call(c, "db_migrate", project=slug))["status"]["up_to_date"]
        res = await call(c, "backend_test", project=slug)
        assert res["ok"], res.get("results", {}).get("failures")
        assert res["results"]["failed"] == 0 and res["results"]["total"] >= 30
        assert res["coverage_percent"] >= 80
        check = await call(c, "backend_openapi_check", project=slug)
        assert check["in_sync"], check

        # A destructive change is caught by review and needs confirmation to apply.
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
        assert done["ok"] and done["backup"]
