"""The other side of a many-to-many relation: ``Tag.products`` also shows as a read-only ``Product.tag_ids``.

Checked here: which relations get an inverse (not when the linking records belong to users, not for a relation
to the entity itself, not when the target links back itself or the name is taken), ``back_populates`` naming,
the read schema of the design, and the FastAPI, Django and frontend code generated from it. The generated
projects' own test suites (``SDLC_SLOW_TESTS=1``, the end-to-end tests of each pack) exercise the inverse
side against a database.
"""

from __future__ import annotations

from mcp import Client

from sdlc_forge.app import App
from sdlc_forge.services import api, codegen_django, codegen_express, codegen_python, codegen_ts, datamodel
from sdlc_forge.services.common import get_project

from .test_phase3_backend import call

ENTITIES = [
    {"name": "User", "fields": [{"name": "email", "type": "email", "unique": True}]},
    {"name": "Product", "fields": [{"name": "name", "type": "string", "max_length": 80}]},
    {
        "name": "Tag",
        "id_type": "uuid",
        "soft_delete": True,
        "fields": [{"name": "label", "type": "string", "max_length": 40}],
        "relations": [{"name": "products", "target": "Product", "kind": "many_to_many"}],
    },
    {
        "name": "Collection",
        "fields": [{"name": "title", "type": "string", "max_length": 80}],
        "relations": [
            {"name": "items", "target": "Product", "kind": "many_to_many", "back_populates": "collections"},
            {"name": "related", "target": "Collection", "kind": "many_to_many"},
        ],
    },
    {
        "name": "Basket",  # owned by a user: other users' basket ids must not show on products
        "fields": [{"name": "note", "type": "string", "max_length": 80}],
        "relations": [
            {"name": "owner", "target": "User"},
            {"name": "products", "target": "Product", "kind": "many_to_many"},
        ],
    },
]


async def test_inverse_side_of_many_to_many(app: App) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Links", init_git=False))["slug"]
        await call(c, "data_model_define", project=slug, entities=ENTITIES)
        for ent in ("Product", "Tag", "Collection"):
            await call(c, "api_crud_design", project=slug, entity=ent)
    with app.db.session() as s:
        p = get_project(s, slug)
        ents = datamodel._entities(s, p)
        by_name = {e.name: e for e in ents}
        product = by_name["Product"]
        inverse = {x["ids_field"]: x for x in datamodel.m2m_inverse(product, by_name)}
        # Tag (default name) and Collection (back_populates); never Basket (owned), never Collection.related
        assert set(inverse) == {"tag_ids", "collection_ids"}
        assert inverse["tag_ids"]["name"] == "tags" and inverse["tag_ids"]["soft_delete"] is True
        assert inverse["collection_ids"]["relation"]["name"] == "items"
        assert datamodel.m2m_inverse(by_name["Collection"], by_name) == []  # itself only
        assert datamodel.m2m_inverse(by_name["Basket"], by_name) == []

        schemas = api.build_openapi(s, p)["components"]["schemas"]
        read = schemas["ProductRead"]
        assert read["properties"]["tag_ids"]["readOnly"] is True
        assert read["properties"]["tag_ids"]["items"] == {"type": "string", "format": "uuid"}
        assert {"tag_ids", "collection_ids"} <= set(read["required"])
        assert "basket_ids" not in read["properties"]
        for kind in ("ProductCreate", "ProductUpdate"):  # set on the other side only
            assert "tag_ids" not in schemas[kind]["properties"]

        # FastAPI: a view-only relationship and a property skipping soft-deleted tags
        model = codegen_python.build_model(product, by_name)
        assert "tags: Mapped[list[Tag]] = relationship(secondary='tags_products', viewonly=True)" in model
        assert "return sorted(item.id for item in self.tags if item.deleted_at is None)" in model
        assert "return sorted(item.id for item in self.collections)" in model
        assert "from app.models.tag import Tag" in model
        schema = codegen_python.build_schema(product, by_name)
        read_part = schema[schema.index("class ProductRead") :]
        assert "tag_ids: list[uuid.UUID]" in read_part and "collection_ids: list[int]" in read_part
        create_part = schema[schema.index("class ProductCreate") : schema.index("class ProductUpdate")]
        assert "tag_ids" not in create_part

        # Django: the property queries the source model; the serializer field is read-only
        dj = codegen_django.build_model(product, by_name)
        assert "rows = Tag.objects.filter(products=self).filter(deleted_at__isnull=True)" in dj
        assert "rows = Collection.objects.filter(items=self)" in dj
        ser = codegen_django.build_serializers(product, by_name)
        assert "tag_ids = serializers.ListField(child=serializers.UUIDField(), read_only=True" in ser

        # frontend: shown on the detail page, never in the forms
        meta = codegen_ts.build_meta(ents, api._endpoints(s, p), auth=False, default_role=None)
        pm = next(e for e in meta["entities"] if e["name"] == "Product")
        detail = {f["name"]: f for f in pm["detailFields"]}
        assert detail["tag_ids"]["type"] == "references" and detail["tag_ids"]["reference"] == {
            "entity": "Tag"
        }
        assert detail["collection_ids"]["label"] == "Collections"
        assert all(f["name"] != "tag_ids" for f in pm["createFields"] + pm["updateFields"])

        # Express: the meta's backlinks (join table read from this side, soft-deleted tags left out)
        back = codegen_express.entity_meta(product, by_name)["backlinks"]
        assert back["tag_ids"] == {
            "table": "tags_products",
            "left": "product_id",
            "right": "tag_id",
            "source": "tags",
            "softDelete": True,
        }
        assert "backlinks" not in codegen_express.entity_meta(by_name["Basket"], by_name)
        assert "  tag_ids: z.array(z.string())," in codegen_express.build_model(product, by_name)
