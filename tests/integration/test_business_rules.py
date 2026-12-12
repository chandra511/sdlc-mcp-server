"""Business rules in the data model: field rules, who may set a field, status workflows, calculated fields and
checks on referenced records.

The generated apps' own test suites prove the rules are enforced (each rule gets API tests). These tests check
the design side: validation, the action endpoints, the OpenAPI contract and the files every pack writes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from sdlc_forge.app import App
from sdlc_forge.core.errors import SDLCError
from sdlc_forge.services import rules

from .test_phase3_backend import call

USER = {
    "name": "User",
    "fields": [
        {"name": "email", "type": "email", "unique": True},
        {"name": "password_hash", "type": "string", "max_length": 255},
        {
            "name": "role",
            "type": "enum",
            "enum_values": ["customer", "staff", "admin"],
            "default": "customer",
            "write_roles": ["admin"],
        },
    ],
}
PRODUCT = {
    "name": "Product",
    "fields": [
        {"name": "name", "type": "string", "max_length": 120, "min_length": 2},
        {
            "name": "sku",
            "type": "string",
            "max_length": 12,
            "pattern": "[A-Z]{3}-[0-9]{3}",
            "example": "BRD-001",
        },
        {"name": "price", "type": "decimal", "precision": 8, "scale": 2, "min": 0.5, "max": 500},
        {"name": "available", "type": "boolean", "default": True},
    ],
}
ORDER: dict[str, Any] = {
    "name": "Order",
    "fields": [
        {"name": "quantity", "type": "integer", "min": 1, "max": 50},
        {"name": "status", "type": "enum", "enum_values": ["new", "baking", "ready", "cancelled"]},
        {"name": "pickup_date", "type": "date", "date_rule": "future", "label": "Pickup date"},
        {"name": "total", "type": "decimal", "precision": 10, "scale": 2, "nullable": True},
        {"name": "reference", "type": "string", "max_length": 20, "access": "create_only", "nullable": True},
    ],
    "relations": [{"name": "customer", "target": "User"}, {"name": "product", "target": "Product"}],
    "workflow": {
        "field": "status",
        "initial": "new",
        "transitions": [
            {"name": "start_baking", "from": ["new"], "to": "baking", "roles": ["staff", "admin"]},
            {"name": "mark_ready", "from": ["baking"], "to": "ready", "roles": ["staff"], "label": "Ready!"},
            {"name": "cancel", "from": ["new"], "to": "cancelled"},
        ],
    },
    "computed": [{"field": "total", "expression": "quantity * product.price"}],
    "checks": [{"relation": "product", "field": "available", "equals": True, "message": "not available"}],
}


async def _design(c: Client, preset: str = "fastapi-react-postgres") -> str:
    slug = (await call(c, "project_create", name="Rules", init_git=False, stack_preset=preset))["slug"]
    v = await call(c, "data_model_define", project=slug, entities=[USER, PRODUCT, ORDER])
    assert v["validation"]["valid"], v["validation"]["issues"]
    await call(c, "api_crud_design", project=slug, entity="Product")
    await call(c, "api_crud_design", project=slug, entity="Order")
    return slug


def test_expression_parser() -> None:
    tree = rules.parse_expression("quantity * product.price + 2")
    assert tree == {
        "op": "+",
        "left": {"op": "*", "left": {"field": "quantity"}, "right": {"rel": "product", "field": "price"}},
        "right": {"num": "2"},
    }
    assert rules.parse_expression("-(a - 1.5) / b")["op"] == "/"
    assert rules.expression_refs(tree) == [(None, "quantity"), ("product", "price")]
    for bad in ("", "a +", "a ** b", "max(a, b)", "(a", "a b"):
        with pytest.raises(SDLCError):
            rules.parse_expression(bad)


async def test_rules_are_stored_validated_and_compiled(app: App) -> None:
    async with Client(app.server) as c:
        slug = await _design(c)
        ents = {e["name"]: e for e in await call(c, "data_model_list", project=slug)}
        order = ents["Order"]
        assert order["rules"]["workflow"]["initial"] == "new"
        assert order["rules"]["workflow"]["transitions"][2]["label"] == "Cancel"
        cols = {col["name"]: col for col in order["columns"]}
        assert cols["status"]["server_set"] and cols["total"]["server_set"]
        assert cols["status"]["default"] == "new"  # the workflow's initial state
        assert cols["reference"]["create_only"] and not cols["reference"]["server_set"]
        assert cols["pickup_date"]["date_rule"] == "future" and cols["pickup_date"]["label"] == "Pickup date"

        # the OpenAPI contract: server-set fields are read-only and left out of request bodies
        spec = _openapi(app, slug)
        schemas = spec["components"]["schemas"]
        assert "status" not in schemas["OrderCreate"]["properties"]
        assert "total" not in schemas["OrderCreate"]["properties"]
        assert "reference" in schemas["OrderCreate"]["properties"]
        assert "reference" not in schemas["OrderUpdate"]["properties"]
        assert schemas["OrderRead"]["properties"]["status"].get("readOnly") or any(
            p.get("readOnly") for p in schemas["OrderRead"]["properties"]["status"].get("anyOf", [])
        )
        assert schemas["OrderCreate"]["properties"]["quantity"]["minimum"] == 1
        assert schemas["ProductCreate"]["properties"]["sku"]["pattern"] == "[A-Z]{3}-[0-9]{3}"
        assert schemas["UserCreate"]["properties"]["role"]["x-write-roles"] == ["admin"]

        # each workflow action is an endpoint with the action's roles
        eps = {(e["method"], e["path"]): e for e in await call(c, "api_list", project=slug)}
        start = eps[("POST", "/api/v1/orders/{order_id}/transitions/start-baking")]
        assert start["roles"] == ["staff", "admin"] and start["response"] == "Order.read"
        assert start["operation_id"] == "start_baking_order"
        cancel = eps[("POST", "/api/v1/orders/{order_id}/transitions/cancel")]
        assert cancel["roles"] == [] and cancel["auth_required"]
        assert not any("/transitions/" in path for _, path in eps if path.startswith("/api/v1/products"))

        meta = rules.metadata(_entity(app, slug, "Order"), {})
        assert meta["server_set"] == ["status", "total"] and meta["create_only"] == ["reference"]
        assert meta["computed"][0]["relations"] == [("product", "product_id")]
        assert meta["checks"][0] == {
            "fk": "product_id",
            "relation": "product",
            "target": "Product",
            "field": "available",
            "equals": True,
            "message": "not available",
            "on": ["create", "update"],
        }


def _openapi(app: App, slug: str) -> dict[str, Any]:
    from sqlalchemy import select

    from sdlc_forge.db.models import Project
    from sdlc_forge.services import api

    with app.db.session() as s:
        p = s.scalar(select(Project).where(Project.slug == slug))
        assert p is not None
        return api.build_openapi(s, p)


def _entity(app: App, slug: str, name: str) -> Any:
    from sqlalchemy import select

    from sdlc_forge.db.models import DataEntity, Project

    with app.db.session() as s:
        p = s.scalar(select(Project).where(Project.slug == slug))
        assert p is not None
        ent = s.scalar(select(DataEntity).where(DataEntity.project_id == p.id, DataEntity.name == name))
        assert ent is not None
        s.expunge(ent)
        return ent


BAD = [
    ({"fields": [{"name": "n", "type": "string", "min": 1}]}, "bound-on-type"),
    ({"fields": [{"name": "n", "type": "integer", "min": 5, "max": 1}]}, "min-above-max"),
    ({"fields": [{"name": "n", "type": "integer", "date_rule": "future"}]}, "date-rule-on-type"),
    ({"fields": [{"name": "n", "type": "string", "max_length": 9, "pattern": "("}]}, "bad-pattern"),
    (
        {"fields": [{"name": "n", "type": "string", "max_length": 9, "pattern": "(?P<x>a)"}]},
        "pattern-portability",
    ),
    (
        {"fields": [{"name": "n", "type": "string", "max_length": 9, "pattern": "[a-z]+"}]},
        "pattern-without-example",
    ),
    (
        {"fields": [{"name": "n", "type": "string", "max_length": 9, "pattern": "[a-z]+", "example": "A1"}]},
        "example-mismatch",
    ),
    (
        {"fields": [{"name": "n", "type": "string", "max_length": 9, "access": "read_only"}]},
        "server-set-needs-default",
    ),
    (
        {"fields": [{"name": "n", "type": "integer"}], "workflow": {"field": "n", "initial": "a"}},
        "workflow-field",
    ),
    (
        {
            "fields": [{"name": "s", "type": "enum", "enum_values": ["a", "b", "c"]}],
            "workflow": {
                "field": "s",
                "initial": "a",
                "transitions": [{"name": "go", "from": ["a"], "to": "z"}],
            },
        },
        "transition-state",
    ),
    (
        {
            "fields": [{"name": "s", "type": "enum", "enum_values": ["a", "b", "c"]}],
            "workflow": {
                "field": "s",
                "initial": "a",
                "transitions": [{"name": "go", "from": ["a"], "to": "b"}],
            },
        },
        "unreachable-state",
    ),
    (
        {
            "fields": [{"name": "t", "type": "string", "max_length": 9}],
            "computed": [{"field": "t", "expression": "1"}],
        },
        "computed-field",
    ),
    (
        {"fields": [{"name": "t", "type": "integer"}], "computed": [{"field": "t", "expression": "x * 2"}]},
        "computed-ref",
    ),
    (
        {"fields": [{"name": "t", "type": "integer"}], "computed": [{"field": "t", "expression": "t +"}]},
        "computed-expression",
    ),
    (
        {"fields": [{"name": "t", "type": "integer"}], "checks": [{"relation": "nope", "field": "x"}]},
        "check-relation",
    ),
]


@pytest.mark.parametrize(("spec", "rule"), BAD, ids=[r for _, r in BAD])
async def test_rule_validation(app: App, spec: dict[str, Any], rule: str) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Bad", init_git=False))["slug"]
        out = await call(c, "data_model_define", project=slug, entities=[{"name": "Thing", **spec}])
        assert rule in {i["rule"] for i in out["validation"]["issues"]}, out["validation"]["issues"]


FILES = {
    "fastapi-react-postgres": ("app/core/rules.py", "app/core/rules_data.py", "app/api/v1/orders.py"),
    "django-react-postgres": ("app/core/rules.py", "app/core/rules_data.py", "app/api/v1/orders.py"),
    "express-react-postgres": ("src/core/rules.ts", "src/core/rules-data.ts", "src/api/v1/orders.ts"),
}


@pytest.mark.parametrize("preset", list(FILES))
async def test_packs_write_the_rule_engine_routes_and_tests(app: App, preset: str) -> None:
    async with Client(app.server) as c:
        slug = await _design(c, preset)
        await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        await call(c, "backend_add_auth", project=slug, default_role="customer")
        backend = Path(app.workspace.project_path(slug, "backend"))
        engine, data, router = (backend / rel for rel in FILES[preset])
        assert "def enforce" in engine.read_text() or "export async function enforce" in engine.read_text()
        text = data.read_text()
        assert (
            '"start_baking"' in text
            and '"quantity * product.price"' in text
            and '"date_rule": "future"' in text
        )
        routes = router.read_text()
        for action in ("start_baking", "mark_ready", "cancel"):
            assert f"/transitions/{action.replace('_', '-')}" in routes
        tests = "\n".join(
            p.read_text() for p in (backend / "tests").rglob("*") if p.is_file() and "orders" in p.name
        )
        for case in (
            "enforces_field_rules",
            "rejects_server_set_fields",
            "checks_product_available",
            "test_start_baking_order",
            "start_baking_order_from_wrong_state",
            "start_baking_order_forbidden_without_role",
        ):
            assert case in tests, case

        await call(c, "frontend_scaffold", project=slug)
        meta = json.loads(
            Path(app.workspace.project_path(slug, "frontend/src/entities.meta.json")).read_text()
        )
        order = next(e for e in meta["entities"] if e["name"] == "Order")
        assert [t["name"] for t in order["workflow"]["transitions"]] == [
            "start_baking",
            "mark_ready",
            "cancel",
        ]
        assert order["workflow"]["transitions"][1]["label"] == "Ready!"
        create = {f["name"]: f for f in order["createFields"]}
        assert "status" not in create and "total" not in create
        assert create["quantity"]["min"] == 1 and create["pickup_date"]["dateRule"] == "future"
        assert "reference" in create
        assert "reference" not in {f["name"] for f in order["updateFields"]}
        entities_ts = Path(app.workspace.project_path(slug, "frontend/src/entities.ts")).read_text()
        assert "start_baking: api.startBakingOrder" in entities_ts
