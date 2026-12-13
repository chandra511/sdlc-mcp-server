"""Python code builders for the Django + Django REST framework pack: models, serializers, services, routes,
factories, tests and seed data, derived from the data model and the API design. The generated API has the
same contract as the FastAPI pack (paths, operation ids, schemas, status codes, error bodies), so the
generated frontend and the OpenAPI contract check work unchanged."""

from __future__ import annotations

import hashlib
from typing import Any

from sdlc_forge.db.models import ApiEndpoint, DataEntity
from sdlc_forge.services import codegen_python as cg
from sdlc_forge.services import datamodel, sampledata

HEADER = cg.HEADER
INT_MAX = 2_147_483_647
_ON_DELETE = {"cascade": "CASCADE", "set_null": "SET_NULL", "restrict": "PROTECT"}
DJANGO_TESTS = cg.TestFlavor(
    imports=["from tests.client import JsonClient"],
    client_type="JsonClient",
    db_type="None",
    refresh="{obj}.refresh_from_db()",
)


def _index_name(prefix: str, table: str, cols: list[str]) -> str:
    """Django limits index names to 30 characters: long names keep a readable prefix plus a hash."""
    name = f"{prefix}_{table}_{'_'.join(cols)}"
    if len(name) <= 30:
        return name
    digest = hashlib.sha1(name.encode(), usedforsecurity=False).hexdigest()[:8]
    return f"{name[:21]}_{digest}"


def _fk_relation(ent: DataEntity, column: str) -> dict[str, Any] | None:
    return next(
        (
            r
            for r in ent.relations
            if r["kind"] in ("many_to_one", "one_to_one") and f"{r['name']}_id" == column
        ),
        None,
    )


def _related_name(ent: DataEntity, rel: dict[str, Any], by_name: dict[str, DataEntity]) -> str:
    """The reverse accessor for a foreign key: the target's one_to_many relation that points back at it,
    or "+" (no reverse accessor, so several keys to one model never clash)."""
    target = by_name.get(rel["target"])
    if target is None:
        return "+"
    for back in target.relations:
        if (
            back["kind"] == "one_to_many"
            and back["target"] == ent.name
            and cg._back_fk(target, back, by_name) == f"{ent.name}.{rel['name']}_id"
        ):
            return str(back["name"])
    return "+"


# ---- models --------------------------------------------------------------------------------------------


def model_field(c: dict[str, Any]) -> str:
    t = c["type"]
    args: list[str] = []
    if t == "string":
        cls = "CharField"
        args.append(f"max_length={int(c.get('max_length') or 255)}")
    elif t == "email":
        cls = "EmailField"
        args.append(f"max_length={int(c.get('max_length') or 320)}")
    elif t == "url":
        cls = "URLField"
        args.append(f"max_length={int(c.get('max_length') or 2048)}")
    elif t == "enum":
        cls = "CharField"
        values = list(c.get("enum_values") or [])
        args.append(f"max_length={max((len(v) for v in values), default=1)}")
        args.append("choices=[" + ", ".join(f"({v!r}, {v!r})" for v in values) + "]")
    elif t == "decimal":
        cls = "DecimalField"
        args.append(f"max_digits={int(c.get('precision') or 12)}")
        args.append(f"decimal_places={int(c.get('scale') or 2)}")
    else:
        cls = {
            "text": "TextField",
            "integer": "IntegerField",
            "bigint": "BigIntegerField",
            "float": "FloatField",
            "boolean": "BooleanField",
            "date": "DateField",
            "datetime": "DateTimeField",
            "time": "TimeField",
            "uuid": "UUIDField",
            "json": "JSONField",
        }[t]
    if c.get("nullable"):
        args += ["null=True", "blank=True"]
    if c.get("unique"):
        args.append("unique=True")
    elif c.get("index"):
        args.append("db_index=True")
    if c.get("default") is not None:
        args.append(f"default={c['default']!r}")
    if c.get("description"):
        args.append(f"db_comment={c['description']!r}")
    return f"models.{cls}({', '.join(args)})"


def build_model(ent: DataEntity, by_name: dict[str, DataEntity]) -> str:
    cols = datamodel.columns(ent, by_name)
    mixins = (["TimestampMixin"] if ent.timestamps else []) + (["SoftDeleteMixin"] if ent.soft_delete else [])
    lines = [f"class {ent.name}({', '.join([*mixins, 'models.Model'])}):"]
    if ent.description:
        lines += [f'    """{ent.description.replace(chr(34) * 3, "")}"""', ""]
    uses_uuid = False
    for c in cols:
        if c.get("generated") and c["name"] != "id":
            continue  # timestamps and deleted_at come from the mixins
        if c["name"] == "id":
            if ent.id_type == "uuid":
                uses_uuid = True
                lines.append(
                    "    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)"
                )
            else:
                lines.append("    id = models.AutoField(primary_key=True)")
            continue
        if c.get("foreign_key"):
            rel = _fk_relation(ent, c["name"])
            if rel is None or rel["target"] not in by_name:
                continue
            target = rel["target"]
            kind = "OneToOneField" if rel["kind"] == "one_to_one" else "ForeignKey"
            args = [
                repr("self" if target == ent.name else target),
                f"on_delete=models.{_ON_DELETE[c.get('on_delete', 'restrict')]}",
                f"related_name={_related_name(ent, rel, by_name)!r}",
            ]
            if c.get("nullable"):
                args += ["null=True", "blank=True"]
            lines.append(f"    {rel['name']} = models.{kind}({', '.join(args)})")
            continue
        lines.append(f"    {c['name']} = {model_field(c)}")
    for r in ent.relations:
        if r["kind"] != "many_to_many" or r["target"] not in by_name:
            continue
        target = r["target"]
        args = [repr("self" if target == ent.name else target), f"db_table={cg.assoc_table(ent, r)!r}"]
        args.append("related_name='+'")
        if target == ent.name:
            args.append("symmetrical=False")
        lines.append(f"    {r['name']} = models.ManyToManyField({', '.join(args)})")
    for inv in datamodel.m2m_inverse(ent, by_name):  # read-only here: the links are set on the source
        src = by_name[inv["source"]]
        id_t = "uuid.UUID" if src.id_type == "uuid" else "int"
        uses_uuid = uses_uuid or src.id_type == "uuid"
        alive = ".filter(deleted_at__isnull=True)" if inv["soft_delete"] else ""
        lines += [
            "",
            "    @property",
            f"    def {inv['ids_field']}(self) -> list[{id_t}]:",
            f'        """Ids of the {src.name} records linking to this one (read-only here)."""',
            f"        from app.models.{cg.module_name(src)} import {src.name}",
            "",
            f"        rows = {src.name}.objects.filter({inv['relation']['name']}=self){alive}",
            '        return list(rows.order_by("pk").values_list("pk", flat=True))',
        ]
    meta = ["", "    class Meta:", f"        db_table = {ent.table_name!r}"]
    indexes, constraints = [], []
    for i in ent.indexes:
        fields = []
        for col in i["columns"]:
            rel = _fk_relation(ent, col)
            fields.append(rel["name"] if rel else col)
        if i["unique"]:
            name = f"uq_{ent.table_name}_{'_'.join(i['columns'])}"
            constraints.append(f"models.UniqueConstraint(fields={fields!r}, name={name!r})")
        else:
            name = _index_name("ix", ent.table_name, list(i["columns"]))
            indexes.append(f"models.Index(fields={fields!r}, name={name!r})")
    if indexes:
        meta.append(f"        indexes = [{', '.join(indexes)}]")
    if constraints:
        meta.append(f"        constraints = [{', '.join(constraints)}]")
    lines += meta
    head = [HEADER, "from __future__ import annotations", ""]
    if uses_uuid:
        head += ["import uuid", ""]
    head.append("from django.db import models")
    head.append("")
    if mixins:
        head.append(f"from app.core.models import {', '.join(sorted(mixins))}")
    return "\n".join(head).rstrip("\n") + "\n\n\n" + "\n".join(lines) + "\n"


def build_models_init(entities: list[DataEntity]) -> str:
    lines = [HEADER, '"""Every model, imported so Django (and makemigrations) knows all tables."""', ""]
    for e in entities:
        lines.append(f"from app.models.{cg.module_name(e)} import {e.name}")
    lines += ["", "__all__ = [" + ", ".join(repr(e.name) for e in entities) + "]", ""]
    return "\n".join(lines)


# ---- serializers ----------------------------------------------------------------------------------------


def _fk_id_type(ent: DataEntity, column: str, by_name: dict[str, DataEntity]) -> str:
    rel = _fk_relation(ent, column)
    if rel and rel["target"] in by_name:
        return by_name[rel["target"]].id_type
    return "integer"


def drf_field(c: dict[str, Any], *, mode: str, id_type: str | None = None) -> str:
    """A DRF field for a column. mode: create | update | read."""
    t = c["type"]
    args: list[str] = []
    if id_type is not None:  # primary or foreign key
        if id_type == "uuid":
            cls = "UUIDField"
        else:
            cls = "IntegerField"
            if mode != "read":
                args += ["min_value=1", f"max_value={INT_MAX}"]
    elif t in ("string", "text"):
        cls = "CharField"
        if mode != "read":
            if t == "string":
                args.append(f"max_length={int(c.get('max_length') or 255)}")
            args += ["allow_blank=True", "trim_whitespace=False"]
    elif t == "email":
        cls = "EmailField"
        if mode != "read":
            args.append(f"max_length={int(c.get('max_length') or 320)}")
    elif t == "url":
        cls = "URLField"
        if mode != "read":
            args.append(f"max_length={int(c.get('max_length') or 2048)}")
    elif t == "enum":
        cls = "ChoiceField"
        args.append(f"choices={list(c.get('enum_values') or [])!r}")
    elif t == "integer":
        cls = "IntegerField"
        if mode != "read":
            args += [f"min_value={-INT_MAX - 1}", f"max_value={INT_MAX}"]
    elif t == "bigint":
        cls = "IntegerField"
        if mode != "read":
            args += [f"min_value={-(2**63)}", f"max_value={2**63 - 1}"]
    elif t == "decimal":
        cls = "DecimalField"
        args += [f"max_digits={int(c.get('precision') or 12)}", f"decimal_places={int(c.get('scale') or 2)}"]
    else:
        cls = {
            "float": "FloatField",
            "boolean": "BooleanField",
            "date": "DateField",
            "datetime": "DateTimeField",
            "time": "TimeField",
            "uuid": "UUIDField",
            "json": "JSONField",
        }[t]
    if mode == "create":
        if c.get("nullable"):
            args += ["required=False", "allow_null=True", "default=None"]
        elif c.get("default") is not None:
            args.append(f"default={c['default']!r}")
    elif mode == "update":
        args.append("required=False")
        if c.get("nullable"):
            args.append("allow_null=True")
    elif c.get("nullable"):
        args.append("allow_null=True")
    if c.get("description"):
        args.append(f"help_text={c['description']!r}")
    return f"serializers.{cls}({', '.join(args)})"


def build_serializers(ent: DataEntity, by_name: dict[str, DataEntity]) -> str:
    cols = datamodel.columns(ent, by_name)
    visible = [c for c in cols if not datamodel.is_secret(c["name"])]
    has_password = len(visible) != len(cols)
    writable = [c for c in visible if datamodel.is_writable(c, "create")]
    updatable = [c for c in visible if datamodel.is_writable(c, "update")]

    def key_type(c: dict[str, Any]) -> str | None:
        if c["name"] == "id":
            return ent.id_type
        if c.get("foreign_key"):
            return _fk_id_type(ent, c["name"], by_name)
        return None

    def block(mode: str, columns: list[dict[str, Any]]) -> list[str]:
        return [f"    {c['name']} = {drf_field(c, mode=mode, id_type=key_type(c))}" for c in columns]

    create = block("create", writable)
    update = block("update", updatable)
    read = block("read", visible)
    for r in datamodel.m2m_relations(ent, by_name):
        field = datamodel.m2m_ids_field(r)
        target_id = by_name[r["target"]].id_type
        help_text = f"help_text={'Ids of the linked ' + r['target'] + ' records'!r}"
        if target_id == "uuid":
            child, read_child = "serializers.UUIDField()", "serializers.UUIDField()"
        else:
            child = f"serializers.IntegerField(min_value=1, max_value={INT_MAX})"
            read_child = "serializers.IntegerField()"
        create.append(f"    {field} = serializers.ListField(child={child}, required=False, {help_text})")
        update.append(f"    {field} = serializers.ListField(child={child}, required=False, {help_text})")
        read.append(f"    {field} = LinkedIds(child={read_child}, source={r['name']!r}, {help_text})")
    for inv in datamodel.m2m_inverse(ent, by_name):
        child = (
            "serializers.UUIDField()"
            if by_name[inv["source"]].id_type == "uuid"
            else "serializers.IntegerField()"
        )
        text = f"Ids of the {inv['source']} records linking to this one (set on {inv['source']})"
        help_text = f"help_text={text!r}"
        read.append(
            f"    {inv['ids_field']} = serializers.ListField(child={child}, read_only=True, {help_text})"
        )
    if has_password:
        create.append(
            "    password = serializers.CharField(min_length=8, max_length=128, trim_whitespace=False, "
            "write_only=True)"
        )
        update.append(
            "    password = serializers.CharField(min_length=8, max_length=128, trim_whitespace=False, "
            "write_only=True, required=False, allow_null=True)"
        )
    n = ent.name
    desc = (ent.description or f"A {n}.").replace(chr(34) * 3, "")
    body = [
        f"class {n}CreateSerializer(StrictSerializer):",
        f'    """Fields to create a {n}."""',
        "",
        *(create or ["    pass"]),
        "",
        "",
        f"class {n}UpdateSerializer(StrictSerializer):",
        '    """Partial update; every field is optional."""',
        "",
        *(update or ["    pass"]),
        "",
        "",
        f"class {n}ReadSerializer(serializers.Serializer):",
        f'    """{desc}"""',
        "",
        *read,
        "",
        "",
        f"class {n}ListSerializer(serializers.Serializer):",
        f"    items = {n}ReadSerializer(many=True)",
        "    total = serializers.IntegerField()",
        "    limit = serializers.IntegerField()",
        "    offset = serializers.IntegerField()",
    ]
    head = [
        HEADER,
        "from __future__ import annotations",
        "",
        "from rest_framework import serializers",
        "",
        "from app.serializers.base import "
        + ("LinkedIds, StrictSerializer" if datamodel.m2m_relations(ent, by_name) else "StrictSerializer"),
    ]
    return "\n".join(head) + "\n\n\n" + "\n".join(body) + "\n"


# ---- services -------------------------------------------------------------------------------------------


def build_service(ent: DataEntity, by_name: dict[str, DataEntity]) -> str:
    cols = datamodel.columns(ent, by_name)
    fks = {}
    for c in cols:
        if c.get("foreign_key"):
            rel = _fk_relation(ent, c["name"])
            if rel and rel["target"] in by_name:
                fks[c["name"]] = rel["target"]
    required = sorted(
        c["name"]
        for c in cols
        if not c.get("nullable") and not c.get("generated") and not datamodel.is_secret(c["name"])
    )
    has_password = any(datamodel.is_secret(c["name"]) for c in cols)
    links = {
        datamodel.m2m_ids_field(r): (r["name"], r["target"]) for r in datamodel.m2m_relations(ent, by_name)
    }
    lines = [
        f'"""Business logic for {ent.name}. Created once by SDLC Forge; this file is yours to edit."""',
        "",
        "from __future__ import annotations",
        "",
        "from typing import Any",
        "",
    ]
    for m in sorted({ent.name, *fks.values(), *(t for _, t in links.values())}):
        lines.append(f"from app.models.{datamodel.snake(m)} import {m}")
    lines += [
        "from app.services.base import CrudService",
        "",
        "",
        f"class {ent.name}Service(CrudService[{ent.name}]):",
        f"    model = {ent.name}",
        f"    soft_delete = {ent.soft_delete}",
        "    foreign_keys = {" + ", ".join(f"{k!r}: {v}" for k, v in fks.items()) + "}",
        *_set_lines("required_columns", required),
        f"    has_password = {has_password}",
        "    many_to_many = {" + ", ".join(f"{k!r}: ({a!r}, {t})" for k, (a, t) in links.items()) + "}",
        "",
        "    def validate_create(self, data: dict[str, Any]) -> None:",
        "        # Add business rules here, e.g. raise DomainValidationError('...') or ConflictError('...').",
        "        super().validate_create(data)",
        "",
        f"    def validate_update(self, obj: {ent.name}, data: dict[str, Any]) -> None:",
        "        super().validate_update(obj, data)",
    ]
    return "\n".join(lines) + "\n"


# ---- routes ---------------------------------------------------------------------------------------------


def _access(ep: ApiEndpoint) -> str:
    if ep.roles:
        return "roles=(" + ", ".join(repr(r) for r in ep.roles) + ("," if len(ep.roles) == 1 else "") + "), "
    if ep.auth_required:
        return "auth=True, "
    return ""


def _param_kinds(ep: ApiEndpoint, id_types: dict[str, str]) -> dict[str, str]:
    return {
        p: ("uuid" if id_types[p] == "uuid" else "int") if p in id_types else "str"
        for p in cg._PARAM_RE.findall(ep.path)
    }


def _decorator(ep: ApiEndpoint, extra: str, params: dict[str, str]) -> str:
    p = f"params={params!r}, " if params else ""
    return (
        f"@router.{ep.method.lower()}({ep.path!r}, {extra}{p}{_access(ep)}"
        f"summary={(ep.summary or ep.operation_id)!r}, operation_id={ep.operation_id!r})"
    )


def _py_param(kind: str) -> str:
    return {"int": "int", "uuid": "uuid.UUID", "str": "str"}[kind]


def build_views(routes: cg.EntityRoutes) -> str:
    ent = routes.entity
    n = ent.name
    lines: list[str] = []
    serializers: set[str] = set()
    uses_uuid = False
    uses_user = False
    for kind, ep in routes.all():
        fn = cg.ident(ep.operation_id)
        params = cg._PARAM_RE.findall(ep.path)
        kinds = {p: ("uuid" if ent.id_type == "uuid" else "int") for p in params[-1:]}
        kinds = {**{p: "str" for p in params[:-1]}, **kinds}
        sig = ["request: Request"] + [f"{p}: {_py_param(k)}" for p, k in kinds.items()]
        uses_uuid |= "uuid" in kinds.values()
        pid = params[-1] if params else "obj_id"
        # Signed-in calls hand the user to the service, which applies the record-ownership rule.
        signed = bool(ep.auth_required or ep.roles)
        uses_user |= signed
        svc = f"{n}Service(current_user(request))" if signed else f"{n}Service()"
        if kind == "list":
            serializers.add("List")
            lines += [
                _decorator(ep, f"response={n}ListSerializer, query=PAGE_PARAMETERS, ", kinds),
                f"def {fn}({', '.join(sig)}) -> Any:",
                "    page = page_params(request)",
                f"    items, total = {svc}.list(limit=page.limit, offset=page.offset, sort=page.sort)",
                '    return {"items": items, "total": total, "limit": page.limit, "offset": page.offset}',
            ]
        elif kind == "create":
            serializers |= {"Create", "Read"}
            lines += [
                _decorator(
                    ep, f"request={n}CreateSerializer, response={n}ReadSerializer, status_code=201, ", kinds
                ),
                f"def {fn}({', '.join([*sig, 'body: dict[str, Any]'])}) -> Any:",
                f"    return {svc}.create(body)",
            ]
        elif kind == "get":
            serializers.add("Read")
            lines += [
                _decorator(ep, f"response={n}ReadSerializer, ", kinds),
                f"def {fn}({', '.join(sig)}) -> Any:",
                f"    return {svc}.get_or_404({pid})",
            ]
        elif kind == "update":
            serializers |= {"Update", "Read"}
            lines += [
                _decorator(ep, f"request={n}UpdateSerializer, response={n}ReadSerializer, ", kinds),
                f"def {fn}({', '.join([*sig, 'body: dict[str, Any]'])}) -> Any:",
                f"    return {svc}.update({pid}, body)",
            ]
        elif kind == "delete":
            lines += [
                _decorator(ep, "status_code=204, ", kinds),
                f"def {fn}({', '.join(sig)}) -> None:",
                f"    {svc}.delete({pid})",
            ]
        lines += ["", ""]
    for name, ep in sorted(routes.transitions.items()):
        params = cg._PARAM_RE.findall(ep.path)
        kinds = {p: ("uuid" if ent.id_type == "uuid" else "int") for p in params[:1]}
        uses_uuid |= "uuid" in kinds.values()
        uses_user = True
        serializers.add("Read")
        pid = params[0] if params else "obj_id"
        sig = ["request: Request"] + [f"{p}: {_py_param(k)}" for p, k in kinds.items()]
        lines += [
            _decorator(ep, f"response={n}ReadSerializer, status_code=200, ", kinds),
            f"def {cg.ident(ep.operation_id)}({', '.join(sig)}) -> Any:",
            f"    return {n}Service(current_user(request)).transition({pid}, {name!r})",
            "",
            "",
        ]
    routing = (
        ["Router"]
        + (["PAGE_PARAMETERS", "page_params"] if routes.list else [])
        + (["current_user"] if uses_user else [])
    )
    head = [HEADER, "from __future__ import annotations", ""]
    if uses_uuid:
        head.append("import uuid")
    head += [
        "from typing import Any",
        "",
        "from rest_framework.request import Request",
        "",
        f"from app.api.routing import {', '.join(sorted(routing))}",
    ]
    if serializers:
        head.append(
            import_line(
                f"app.serializers.{cg.module_name(ent)}", [f"{n}{s}Serializer" for s in sorted(serializers)]
            )
        )
    first = routes.all() or list(routes.transitions.items())
    tag = (first[0][1].tags or [ent.table_name.title()])[0]
    head += [
        f"from app.services.{cg.module_name(ent)} import {n}Service",
        "",
        f"router = Router(tags=[{tag!r}])",
        "",
        "",
    ]
    return "\n".join(head) + "\n".join(lines).rstrip() + "\n"


def custom_function(ep: ApiEndpoint, id_types: dict[str, str]) -> tuple[str, set[str]]:
    """One stub endpoint (501 until implemented) and the serializer imports it needs."""
    fn = cg.ident(ep.operation_id)
    imports: set[str] = set()
    kinds = _param_kinds(ep, id_types)
    args = ["request: Request"] + [f"{p}: {_py_param(k)}" for p, k in kinds.items()]
    extra = ""
    body = cg._ref(ep.request_body)
    if body:
        cls = f"{body[0]}{body[1].title()}Serializer"
        imports.add(f"{datamodel.snake(body[0])}:{cls}")
        extra += f"request={cls}, "
        args.append("body: dict[str, Any]")
    elif isinstance(ep.request_body, dict):
        extra += "request=dict, "
        args.append("body: dict[str, Any]")
    resp = cg._ref(ep.response)
    if resp:
        cls = f"{resp[0]}{resp[1].title()}Serializer"
        imports.add(f"{datamodel.snake(resp[0])}:{cls}")
        extra += f"response={cls}, "
    if ep.status_codes:
        extra += f"status_code={ep.status_codes[0]}, "
    lines = [
        _decorator(ep, extra, kinds),
        f"def {fn}({', '.join(args)}) -> Any:",
        f'    """{(ep.description or ep.summary or ep.operation_id).replace(chr(34) * 3, "")}"""',
        "    # TODO: implement (designed in docs/api/openapi.yaml). Keep the logic in a service.",
        f"    raise NotImplementedYetError({('Not implemented yet: ' + (ep.summary or fn))!r})",
    ]
    return "\n".join(lines) + "\n", imports


def import_line(module: str, names: list[str]) -> str:
    """`from module import a, b`, wrapped one name per line (as ruff's isort wants) when too long."""
    line = f"from {module} import {', '.join(names)}"
    if len(line) <= 110:
        return line
    return f"from {module} import (\n" + "".join(f"    {n},\n" for n in names) + ")"


def custom_imports_region(serializer_imports: set[str]) -> str:
    by_module: dict[str, set[str]] = {}
    for item in serializer_imports:
        mod, cls = item.split(":")
        by_module.setdefault(mod, set()).add(cls)
    lines = ["# sdlc-forge:begin imports"]
    for mod in sorted(by_module):
        lines.append(f"from app.serializers.{mod} import {', '.join(sorted(by_module[mod]))}  # noqa: F401")
    lines += ["", "# sdlc-forge:end imports"]
    return "\n".join(lines) + "\n"


def custom_header(serializer_imports: set[str]) -> str:
    return (
        '"""Endpoints designed outside the CRUD pattern. Created by SDLC Forge as 501 stubs; this file is\n'
        "yours to edit. backend_generate only refreshes the import block and appends stubs for newly\n"
        'designed endpoints."""\n\n'
        "from __future__ import annotations\n\n"
        "import uuid  # noqa: F401\n"
        "from typing import Any\n\n"
        "from rest_framework.request import Request\n\n"
        "from app.api.routing import Router, current_user  # noqa: F401\n"
        "from app.core.errors import NotImplementedYetError\n\n"
        + custom_imports_region(serializer_imports)
        + '\nrouter = Router(tags=["Custom"])\n'
    )


def build_api_router(entity_modules: list[str], auth: bool, custom: bool) -> str:
    v1 = sorted(entity_modules + (["auth"] if auth else []) + (["custom"] if custom else []))
    lines = [
        HEADER,
        '"""Every router of the API; app/urls.py turns them into URL patterns."""',
        "",
        "from app.api import health",
    ]
    if v1:
        lines.append(f"from app.api.v1 import {', '.join(v1)}")
    lines += ["", "api_routers = [health.router" + "".join(f", {m}.router" for m in v1) + "]", ""]
    return "\n".join(lines)


# ---- test data ------------------------------------------------------------------------------------------


def build_factories(entities: list[DataEntity], by_name: dict[str, DataEntity]) -> str:
    lines = [
        HEADER,
        '"""Test data builders: make_<entity>(db, **overrides) inserts a row (and any required parents);',
        "<entity>_payload(db, **overrides) builds a JSON body for the create endpoint.",
        '`db` is pytest-django\'s database fixture (it only grants database access)."""',
        "",
        "from __future__ import annotations",
        "",
        "import itertools",
        "import uuid  # noqa: F401",
        "from datetime import UTC, date, datetime, time, timedelta  # noqa: F401",
        "from decimal import Decimal  # noqa: F401",
        "from typing import Any",
        "",
    ]
    first_party = [f"from app.models.{cg.module_name(e)} import {e.name}" for e in entities]
    if any(any(datamodel.is_secret(f["name"]) for f in e.fields) for e in entities):
        first_party.append("from app.core.passwords import hash_password")
    lines += sorted(first_party)
    lines += [
        "",
        "_seq = itertools.count(1)",
        'TEST_PASSWORD = "Test-Password-123"  # noqa: S105 - test data',
        "",
    ]
    for e in entities:
        fn = datamodel.snake(e.name)
        cols = [c for c in datamodel.columns(e, by_name) if not c.get("generated")]
        rows, payload = [], []
        for c in cols:
            if c.get("foreign_key"):
                rel = _fk_relation(e, c["name"])
                if rel and rel["required"] and rel["target"] in by_name:
                    parent = datamodel.snake(rel["target"])
                    rows.append(
                        f"    if {c['name']!r} not in overrides:\n"
                        f"        data[{c['name']!r}] = make_{parent}(db).id"
                    )
                    as_json = (
                        f"str(make_{parent}(db).id)"
                        if by_name[rel["target"]].id_type == "uuid"
                        else f"make_{parent}(db).id"
                    )
                    payload.append(
                        f"    if {c['name']!r} not in overrides:\n        data[{c['name']!r}] = {as_json}"
                    )
                continue
            if datamodel.is_secret(c["name"]):
                rows.append(f"    data[{c['name']!r}] = hash_password(TEST_PASSWORD)")
                payload.append('    data["password"] = TEST_PASSWORD')
                continue
            rows.append(f"    data[{c['name']!r}] = {cg._value(c, json_mode=False)}")
            # the API rejects fields only the server sets; role-restricted optional fields stay unset
            restricted = c.get("write_roles") and (c.get("nullable") or c.get("default") is not None)
            if not c.get("server_set") and not restricted:
                payload.append(f"    data[{c['name']!r}] = {cg._value(c, json_mode=True)}")
        lines += [
            "",
            f"def make_{fn}(db: Any = None, **overrides: Any) -> {e.name}:",
            "    n = next(_seq)  # noqa: F841",
            "    data: dict[str, Any] = {}",
            *rows,
            "    data.update(overrides)",
            f"    obj: {e.name} = {e.name}.objects.create(**data)",
            "    return obj",
            "",
            "",
            f"def {fn}_payload(db: Any = None, **overrides: Any) -> dict[str, Any]:",
            "    n = next(_seq)  # noqa: F841",
            "    data: dict[str, Any] = {}",
            *payload,
            "    data.update(overrides)",
            "    return data",
            "",
        ]
    return "\n".join(lines).rstrip() + "\n"


def build_entity_tests(
    routes: cg.EntityRoutes,
    by_name: dict[str, DataEntity],
    user_roles_default: str | None,
    ownership: tuple[str, list[str]] | None = None,
) -> str:
    return cg.build_entity_tests(routes, by_name, user_roles_default, ownership, flavor=DJANGO_TESTS)


def build_seed(entities: list[DataEntity], by_name: dict[str, DataEntity]) -> str:
    order = cg.required_fk_order(entities)
    demo: list[str] = []
    table: dict[str, list[Any]] = {}
    has_pw = any(any(datamodel.is_secret(f["name"]) for f in e.fields) for e in entities)
    lines = [
        HEADER,
        '"""Development seed data: python -m app.seed --count 5',
        '(refuses to run outside dev unless --force)."""',
        "",
        "from __future__ import annotations",
        "",
        "import argparse",
        "import os",
        "import uuid  # noqa: F401",
        "from datetime import UTC, date, datetime, time, timedelta  # noqa: F401",
        "from decimal import Decimal  # noqa: F401",
        "from typing import Any",
        "",
        "import django",
        "",
        'os.environ.setdefault("DJANGO_SETTINGS_MODULE", "app.settings")',
        "django.setup()",
        "",
        "from django.conf import settings  # noqa: E402",
        "from django.db import transaction  # noqa: E402",
        "",
    ]
    first_party = [f"from app.models.{cg.module_name(e)} import {e.name}  # noqa: E402" for e in order]
    if has_pw:
        first_party.append("from app.core.passwords import hash_password  # noqa: E402")
    lines += sorted(first_party)
    lines += [
        "",
        'SEED_PASSWORD = "ChangeMe-Seed-123"  # noqa: S105  # nosec B105 - development seed data only',
        "__SAMPLES__",
        "",
        "",
        "def seed(count: int) -> dict[str, int]:",
        "    created: dict[str, int] = {}",
        "    pools: dict[str, list[Any]] = {}",
        "    data: dict[str, Any]",
        "    obj: Any",
        "    with transaction.atomic():",
    ]
    for e in order:
        lines.append(f"        pools[{e.name!r}] = []")
        roles = sampledata.demo_roles(e)
        if roles:
            demo = roles
            lines.append(f"        demo_roles = {roles!r}  # one demo account per role: <role>@example.com")
            lines.append("        for n in range(1, count + 1 + len(demo_roles)):")
        else:
            lines.append("        for n in range(1, count + 1):")
        lines.append("            data = {}")
        for c in datamodel.columns(e, by_name):
            if c.get("generated"):
                continue
            if c.get("foreign_key"):
                rel = _fk_relation(e, c["name"])
                if rel and rel["target"] in cg.pools_keys(order, e):
                    lines.append(f"            parents = pools[{rel['target']!r}]")
                    lines.append(
                        f"            data[{c['name']!r}] = "
                        "parents[(n - 1) % len(parents)].pk if parents else None"
                    )
                continue
            if datamodel.is_secret(c["name"]):
                lines.append(f"            data[{c['name']!r}] = hash_password(SEED_PASSWORD)")
                continue
            value = sampledata.py_expr(c, e.name, table) or cg._value(c, json_mode=False)
            lines.append(f"            data[{c['name']!r}] = {value}")
        lines += [
            *(
                [
                    "            if n > count:",
                    "                data['email'] = f'{demo_roles[n - count - 1]}@example.com'",
                    *(
                        ["                data['role'] = demo_roles[n - count - 1]"]
                        if sampledata.demo_sets_role(e)
                        else []
                    ),
                ]
                if roles
                else []
            ),
            f"            obj = {e.name}.objects.create(**data)",
            f"            pools[{e.name!r}].append(obj)",
            f"        created[{e.name!r}] = count",
        ]
    lines += [
        "    return created",
        "",
        "",
        "def main() -> None:",
        "    parser = argparse.ArgumentParser(description='Insert development seed data')",
        "    parser.add_argument('--count', type=int, default=5)",
        "    parser.add_argument('--force', action='store_true', help='allow outside dev')",
        "    args = parser.parse_args()",
        "    if not settings.IS_DEV and not args.force:",
        "        raise SystemExit('refusing to seed outside dev/test (pass --force if you really mean it)')",
        "    print(seed(args.count))",
        *(["    print(f'Seeded users can log in with password: {SEED_PASSWORD}')"] if has_pw else []),
        *([f"    print('Demo accounts: {', '.join(r + '@example.com' for r in demo)}')"] if demo else []),
        "",
        "",
        "if __name__ == '__main__':",
        "    main()",
    ]
    block = sampledata.py_block(table) if table else []
    at = lines.index("__SAMPLES__")
    lines[at : at + 1] = block
    return "\n".join(lines) + "\n"


def _set_lines(name: str, items: list[str]) -> list[str]:
    """`    name = frozenset({...})`, one item per line when it would not fit in 110 columns."""
    one = f"    {name} = frozenset({{" + ", ".join(repr(r) for r in items) + "})"
    if len(one) <= 110:
        return [one]
    return [
        f"    {name} = frozenset(",
        "        {",
        *(f"            {r!r}," for r in items),
        "        }",
        "    )",
    ]
