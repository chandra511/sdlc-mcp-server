"""Logical data model: entities, fields and relations. The single source for ER diagrams, OpenAPI schemas
and (in Phase 3) SQLAlchemy models and Alembic migrations."""

from __future__ import annotations

import keyword
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.db.models import DataEntity, Project
from sdlc_forge.services import rules as rules_svc
from sdlc_forge.services.common import NotFoundError, to_dict

FIELD_TYPES = (
    "string",
    "text",
    "integer",
    "bigint",
    "float",
    "decimal",
    "boolean",
    "date",
    "datetime",
    "time",
    "uuid",
    "json",
    "enum",
    "email",
    "url",
)
RELATION_KINDS = ("many_to_one", "one_to_many", "one_to_one", "many_to_many")
ON_DELETE = ("cascade", "set_null", "restrict")
ID_TYPES = ("integer", "uuid")

_ENTITY_RE = re.compile(r"^[A-Z][A-Za-z0-9]{0,62}$")
_SNAKE_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
RESERVED_FIELDS = {"metadata", "registry", "query", "session", "type_annotation_map", "__tablename__"}
# Names of types the generated models annotate with: a field with one of these names would shadow the type
# inside its own class (e.g. `date: date | None`), which breaks the generated code.
TYPE_NAMES = {
    "date",
    "datetime",
    "time",
    "timedelta",
    "uuid",
    "decimal",
    "str",
    "int",
    "float",
    "bool",
    "list",
    "dict",
    "any",
    "json",
}

# JSON-schema / OpenAPI mapping of logical types.
OPENAPI_TYPES: dict[str, dict[str, Any]] = {
    "string": {"type": "string"},
    "text": {"type": "string"},
    "integer": {"type": "integer", "format": "int32"},
    "bigint": {"type": "integer", "format": "int64"},
    "float": {"type": "number", "format": "double"},
    "decimal": {"type": "string", "format": "decimal"},
    "boolean": {"type": "boolean"},
    "date": {"type": "string", "format": "date"},
    "datetime": {"type": "string", "format": "date-time"},
    "time": {"type": "string", "format": "time"},
    "uuid": {"type": "string", "format": "uuid"},
    "json": {"type": "object", "additionalProperties": True},
    "enum": {"type": "string"},
    "email": {"type": "string", "format": "email"},
    "url": {"type": "string", "format": "uri"},
}


def pluralize(word: str) -> str:
    if re.search(r"[^aeiou]y$", word):
        return word[:-1] + "ies"
    if re.search(r"(s|x|z|ch|sh)$", word):
        return word + "es"
    return word + "s"


def singularize(word: str) -> str:
    if re.search(r"[^aeiou]ies$", word):
        return word[:-3] + "y"
    if re.search(r"(s|x|z|ch|sh)es$", word):
        return word[:-2]
    if word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def m2m_ids_field(relation: dict[str, Any]) -> str:
    """API field carrying the ids of a many-to-many relation: products -> product_ids."""
    return f"{singularize(relation['name'])}_ids"


def m2m_relations(ent: DataEntity, by_name: dict[str, DataEntity]) -> list[dict[str, Any]]:
    """The entity's many-to-many relations whose target exists."""
    return [r for r in ent.relations if r["kind"] == "many_to_many" and r["target"] in by_name]


OWNER_NAMES = ("owner", "user", "created_by", "author", "customer")


def owner_relation(ent: DataEntity, by_name: dict[str, DataEntity]) -> dict[str, Any] | None:
    """The many_to_one reference to User that makes a user the owner of a record (None if there is none).
    With several, a relation named owner/user/created_by/author/customer wins, else the first."""
    if ent.name == "User" or "User" not in by_name:
        return None
    refs = [r for r in ent.relations if r["kind"] == "many_to_one" and r["target"] == "User"]
    return next((r for name in OWNER_NAMES for r in refs if r["name"] == name), refs[0] if refs else None)


def m2m_inverse(ent: DataEntity, by_name: dict[str, DataEntity]) -> list[dict[str, Any]]:
    """Many-to-many relations declared on other entities that link to ``ent``, seen from ``ent``: read-only
    ``<source>_ids`` lists (Tag.products -> Product.tag_ids). The relation's ``back_populates`` names the
    inverse side (default: the source entity, pluralized). Left out:

    * when the linking records belong to users (an owner reference to User): listing them would show other
      users' record ids;
    * for a relation to the entity itself, and when ``ent`` declares a many-to-many back to the source;
    * when the name is already taken on ``ent``.

    Each item: ``name`` (the relation on ``ent``), ``ids_field``, ``source`` (entity name), ``relation`` (the
    source's relation dict) and ``soft_delete`` (soft-deleted source records are left out)."""
    taken = {c["name"] for c in columns(ent, by_name)} | {r["name"] for r in ent.relations}
    taken |= {m2m_ids_field(r) for r in m2m_relations(ent, by_name)}
    declared_back = {r["target"] for r in m2m_relations(ent, by_name)}
    out: list[dict[str, Any]] = []
    for src in by_name.values():
        if src.name == ent.name or src.name in declared_back or owner_relation(src, by_name) is not None:
            continue
        for r in m2m_relations(src, by_name):
            if r["target"] != ent.name:
                continue
            name = str(r.get("back_populates") or pluralize(snake(src.name)))
            ids_field = f"{singularize(name)}_ids"
            if name in taken or ids_field in taken:
                continue
            taken |= {name, ids_field}
            out.append(
                {
                    "name": name,
                    "ids_field": ids_field,
                    "source": src.name,
                    "relation": r,
                    "soft_delete": bool(src.soft_delete),
                }
            )
    return out


def snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()


def default_table(name: str) -> str:
    return pluralize(snake(name))


# ---- normalisation ---------------------------------------------------------------


def _norm_field(f: dict[str, Any]) -> dict[str, Any]:
    out = {
        "name": str(f.get("name", "")).strip(),
        "type": str(f.get("type", "string")).strip(),
        "nullable": bool(f.get("nullable", False)),
        "unique": bool(f.get("unique", False)),
        "index": bool(f.get("index", False)),
        "default": f.get("default"),
        "max_length": f.get("max_length"),
        "description": str(f.get("description", "") or ""),
        "enum_values": list(f.get("enum_values") or []),
        "precision": f.get("precision"),
        "scale": f.get("scale"),
        **rules_svc.norm_field(f),
    }
    if out["type"] == "email" and out["max_length"] is None:
        out["max_length"] = 320
    if out["type"] == "url" and out["max_length"] is None:
        out["max_length"] = 2048
    return out


def _norm_relation(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": str(r.get("name", "")).strip(),
        "target": str(r.get("target", "")).strip(),
        "kind": str(r.get("kind", "many_to_one")).strip(),
        "required": bool(r.get("required", True)),
        "on_delete": str(r.get("on_delete", "restrict")).strip(),
        "back_populates": (str(r["back_populates"]).strip() if r.get("back_populates") else None),
        "description": str(r.get("description", "") or ""),
    }


def entity_dict(e: DataEntity) -> dict[str, Any]:
    return to_dict(e)


def upsert_entities(
    s: Session, project: Project, entities: list[dict[str, Any]], replace: bool
) -> dict[str, Any]:
    names = [str(e.get("name", "")) for e in entities]
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise SDLCError(f"entity defined more than once: {', '.join(dupes)}")
    existing = {e.name: e for e in s.scalars(select(DataEntity).where(DataEntity.project_id == project.id))}
    created, updated = [], []
    for spec in entities:
        name = str(spec.get("name", "")).strip()
        if not _ENTITY_RE.match(name):
            raise SDLCError(f"entity name {name!r} must be PascalCase (e.g. 'TaskComment')")
        id_type = spec.get("id_type", "integer")
        if id_type not in ID_TYPES:
            raise SDLCError(f"id_type must be one of {ID_TYPES}")
        ent = existing.get(name)
        if ent is None:
            ent = DataEntity(project_id=project.id, name=name)
            s.add(ent)
            created.append(name)
        else:
            updated.append(name)
        ent.table_name = str(spec.get("table_name") or default_table(name))
        ent.description = str(spec.get("description", "") or "")
        ent.id_type = id_type
        ent.fields = [_norm_field(f) for f in spec.get("fields", [])]
        ent.relations = [_norm_relation(r) for r in spec.get("relations", [])]
        ent.indexes = [
            {"columns": list(i.get("columns", [])), "unique": bool(i.get("unique", False))}
            for i in spec.get("indexes", [])
        ]
        ent.timestamps = bool(spec.get("timestamps", True))
        ent.soft_delete = bool(spec.get("soft_delete", False))
        ent.rules = rules_svc.norm_entity(spec)
    removed = []
    if replace:
        keep = set(names)
        for n, ent in existing.items():
            if n not in keep:
                s.delete(ent)
                removed.append(n)
    s.flush()
    return {"created": created, "updated": updated, "removed": removed}


def remove_entity(s: Session, project: Project, name: str) -> dict[str, Any]:
    ent = s.scalar(select(DataEntity).where(DataEntity.project_id == project.id, DataEntity.name == name))
    if ent is None:
        raise NotFoundError(f"entity {name!r} not found")
    s.delete(ent)
    s.flush()
    refs = [e.name for e in _entities(s, project) if any(r["target"] == name for r in e.relations)]
    return {"removed": name, "still_referenced_by": refs}


def _entities(s: Session, project: Project) -> list[DataEntity]:
    return list(
        s.scalars(select(DataEntity).where(DataEntity.project_id == project.id).order_by(DataEntity.name))
    )


def list_entities(s: Session, project: Project) -> list[dict[str, Any]]:
    return [entity_dict(e) for e in _entities(s, project)]


# ---- derived physical columns -------------------------------------------------------


def columns(ent: DataEntity, by_name: dict[str, DataEntity]) -> list[dict[str, Any]]:
    """Physical columns: id, user fields, FK columns from many_to_one/one_to_one, timestamps."""
    cols: list[dict[str, Any]] = [
        {
            "name": "id",
            "type": ent.id_type,
            "primary_key": True,
            "nullable": False,
            "unique": True,
            "generated": True,
        }
    ]
    controlled, once = rules_svc.server_set(ent), rules_svc.create_only(ent)
    workflow = (getattr(ent, "rules", None) or {}).get("workflow") or {}
    for f in ent.fields:
        if f["name"] == workflow.get("field") and f.get("default") is None:
            f = {**f, "default": workflow.get("initial")}
        cols.append(
            {
                **f,
                "primary_key": False,
                "generated": False,
                "server_set": f["name"] in controlled,
                "create_only": f["name"] in once,
            }
        )
    for r in ent.relations:
        if r["kind"] in ("many_to_one", "one_to_one"):
            target = by_name.get(r["target"])
            cols.append(
                {
                    "name": f"{r['name']}_id",
                    "type": target.id_type if target else "integer",
                    "primary_key": False,
                    "nullable": not r["required"],
                    "unique": r["kind"] == "one_to_one",
                    "index": True,
                    "foreign_key": f"{target.table_name if target else default_table(r['target'])}.id",
                    "on_delete": r["on_delete"],
                    "generated": False,
                    "relation": r["name"],
                }
            )
    if ent.timestamps:
        cols += [
            {
                "name": "created_at",
                "type": "datetime",
                "nullable": False,
                "primary_key": False,
                "generated": True,
            },
            {
                "name": "updated_at",
                "type": "datetime",
                "nullable": False,
                "primary_key": False,
                "generated": True,
            },
        ]
    if ent.soft_delete:
        cols.append(
            {
                "name": "deleted_at",
                "type": "datetime",
                "nullable": True,
                "primary_key": False,
                "generated": True,
            }
        )
    return cols


# ---- validation --------------------------------------------------------------------


def _issue(sev: str, rule: str, entity: str | None, msg: str) -> dict[str, Any]:
    return {"severity": sev, "rule": rule, "entity": entity, "message": msg}


def datamodel_hint(entity: str, name: str) -> str:
    return f"{snake(entity)}_{name}"


def validate(s: Session, project: Project) -> dict[str, Any]:
    ents = _entities(s, project)
    by_name = {e.name: e for e in ents}
    issues: list[dict[str, Any]] = []
    if not ents:
        issues.append(_issue("error", "no-entities", None, "no entities defined"))
    tables = [e.table_name for e in ents]
    for t in sorted({t for t in tables if tables.count(t) > 1}):
        issues.append(
            _issue("error", "duplicate-table", None, f"table name {t!r} used by more than one entity")
        )

    for e in ents:
        implicit = (
            {"id"}
            | ({"created_at", "updated_at"} if e.timestamps else set())
            | ({"deleted_at"} if e.soft_delete else set())
        )
        seen: set[str] = set()
        if not _SNAKE_RE.match(e.table_name):
            issues.append(
                _issue("error", "bad-table-name", e.name, f"table name {e.table_name!r} is not snake_case")
            )
        if not e.fields:
            issues.append(_issue("warning", "no-fields", e.name, "entity has no fields of its own"))
        for f in e.fields:
            n = f["name"]
            if not _SNAKE_RE.match(n):
                issues.append(_issue("error", "bad-field-name", e.name, f"field {n!r} must be snake_case"))
            if keyword.iskeyword(n) or n in RESERVED_FIELDS:
                issues.append(_issue("error", "reserved-name", e.name, f"field {n!r} is a reserved name"))
            elif n in TYPE_NAMES:
                issues.append(
                    _issue(
                        "error",
                        "reserved-name",
                        e.name,
                        f"field {n!r} is the name of a type in the generated code; "
                        f"name it after what it means, e.g. '{datamodel_hint(e.name, n)}'",
                    )
                )
            if n in implicit:
                issues.append(
                    _issue(
                        "error",
                        "implicit-column",
                        e.name,
                        f"field {n!r} is generated automatically; remove it",
                    )
                )
            if n in seen:
                issues.append(_issue("error", "duplicate-field", e.name, f"field {n!r} is defined twice"))
            seen.add(n)
            if f["type"] not in FIELD_TYPES:
                issues.append(
                    _issue(
                        "error",
                        "unknown-type",
                        e.name,
                        f"field {n!r} has unknown type {f['type']!r}; use one of {', '.join(FIELD_TYPES)}",
                    )
                )
            if f["type"] == "enum" and not f["enum_values"]:
                issues.append(
                    _issue("error", "enum-without-values", e.name, f"enum field {n!r} needs enum_values")
                )
            if f["type"] == "enum" and f["default"] is not None and f["default"] not in f["enum_values"]:
                issues.append(
                    _issue(
                        "error",
                        "bad-enum-default",
                        e.name,
                        f"default {f['default']!r} of {n!r} is not one of its enum_values",
                    )
                )
            if f["type"] == "string" and not f["max_length"]:
                issues.append(
                    _issue(
                        "warning",
                        "string-without-length",
                        e.name,
                        f"string field {n!r} has no max_length (use 'text' for long content)",
                    )
                )
            if f["type"] == "decimal" and (f["precision"] is None or f["scale"] is None):
                issues.append(
                    _issue(
                        "warning",
                        "decimal-precision",
                        e.name,
                        f"decimal field {n!r} should set precision and scale (e.g. 12, 2 for money)",
                    )
                )
            if f["type"] == "float" and re.search(r"price|amount|cost|total|balance|money", n):
                issues.append(
                    _issue(
                        "warning",
                        "float-for-money",
                        e.name,
                        f"{n!r} looks like money; use decimal, not float",
                    )
                )
        for r in e.relations:
            rn = r["name"]
            if not _SNAKE_RE.match(rn):
                issues.append(
                    _issue("error", "bad-relation-name", e.name, f"relation {rn!r} must be snake_case")
                )
            if r["kind"] not in RELATION_KINDS:
                issues.append(
                    _issue(
                        "error",
                        "unknown-relation-kind",
                        e.name,
                        f"relation {rn!r}: kind must be one of {', '.join(RELATION_KINDS)}",
                    )
                )
            if r["on_delete"] not in ON_DELETE:
                issues.append(
                    _issue(
                        "error",
                        "bad-on-delete",
                        e.name,
                        f"relation {rn!r}: on_delete must be one of {', '.join(ON_DELETE)}",
                    )
                )
            if r["target"] not in by_name:
                issues.append(
                    _issue(
                        "error",
                        "unknown-target",
                        e.name,
                        f"relation {rn!r} targets undefined entity {r['target']!r}",
                    )
                )
            if rn in seen or (r["kind"] in ("many_to_one", "one_to_one") and f"{rn}_id" in seen):
                issues.append(
                    _issue(
                        "error", "relation-name-clash", e.name, f"relation {rn!r} clashes with a field name"
                    )
                )
            seen.add(rn)
            if r["required"] and r["on_delete"] == "set_null" and r["kind"] in ("many_to_one", "one_to_one"):
                issues.append(
                    _issue(
                        "error",
                        "required-set-null",
                        e.name,
                        f"relation {rn!r} is required, so on_delete cannot be set_null",
                    )
                )
            tgt = by_name.get(r["target"])
            if (
                r["kind"] == "one_to_many"
                and tgt is not None
                and not any(x["target"] == e.name and x["kind"] == "many_to_one" for x in tgt.relations)
            ):
                issues.append(
                    _issue(
                        "error",
                        "one-to-many-without-fk",
                        e.name,
                        f"one_to_many {rn!r} needs a many_to_one from {tgt.name} back to {e.name}",
                    )
                )
        issues += rules_svc.validate(e, by_name)
        col_names = {c["name"] for c in columns(e, by_name)}
        for idx in e.indexes:
            missing = [c for c in idx["columns"] if c not in col_names]
            if missing or not idx["columns"]:
                issues.append(
                    _issue("error", "bad-index", e.name, f"index columns not found: {missing or '[]'}")
                )
        linked = e.relations or any(any(r["target"] == e.name for r in o.relations) for o in ents)
        if len(ents) > 1 and not linked:
            issues.append(_issue("info", "isolated-entity", e.name, "entity has no relations to others"))
    counts = {sev: sum(1 for i in issues if i["severity"] == sev) for sev in ("error", "warning", "info")}
    return {"valid": counts["error"] == 0, "counts": counts, "entities": len(ents), "issues": issues}


# ---- ER diagram --------------------------------------------------------------------

_MERMAID_TYPE = {
    "string": "string",
    "text": "text",
    "integer": "int",
    "bigint": "bigint",
    "float": "float",
    "decimal": "decimal",
    "boolean": "bool",
    "date": "date",
    "datetime": "datetime",
    "time": "time",
    "uuid": "uuid",
    "json": "json",
    "enum": "enum",
    "email": "string",
    "url": "string",
}


def er_diagram(s: Session, project: Project) -> str:
    ents = _entities(s, project)
    if not ents:
        raise SDLCError("no entities yet; define them with data_model_define")
    by_name = {e.name: e for e in ents}
    lines = ["erDiagram"]
    for e in ents:
        lines.append(f"    {e.name} {{")
        for c in columns(e, by_name):
            keys = [
                k
                for k, on in (
                    ("PK", c.get("primary_key")),
                    ("FK", c.get("foreign_key")),
                    ("UK", c.get("unique") and not c.get("primary_key")),
                )
                if on
            ]
            comment = ""
            if c.get("type") == "enum" and c.get("enum_values"):
                comment = ' "' + "|".join(c["enum_values"])[:60] + '"'
            elif c.get("nullable") and not c.get("primary_key"):
                comment = ' "nullable"'
            lines.append(
                f"        {_MERMAID_TYPE.get(c['type'], c['type'])} {c['name']}"
                f"{' ' + ','.join(keys) if keys else ''}{comment}"
            )
        lines.append("    }")
    for e in ents:
        for r in e.relations:
            tgt = by_name.get(r["target"])
            if tgt is None:
                continue
            label = r["name"].replace('"', "'")
            if r["kind"] == "many_to_one":
                left = "||" if r["required"] else "|o"
                lines.append(f'    {tgt.name} {left}--o{{ {e.name} : "{label}"')
            elif r["kind"] == "one_to_one":
                left = "||" if r["required"] else "|o"
                lines.append(f'    {tgt.name} {left}--o| {e.name} : "{label}"')
            elif r["kind"] == "many_to_many" and (
                # draw a mutual many_to_many pair only once
                e.name <= tgt.name
                or not any(x["target"] == e.name and x["kind"] == "many_to_many" for x in tgt.relations)
            ):
                lines.append(f'    {e.name} }}o--o{{ {tgt.name} : "{label}"')
            # one_to_many is the inverse of a many_to_one already drawn.
    return "\n".join(lines) + "\n"


# ---- schemas for OpenAPI ----------------------------------------------------------


def _prop(c: dict[str, Any]) -> dict[str, Any]:
    p = dict(OPENAPI_TYPES.get(c["type"], {"type": "string"}))
    if c["type"] == "enum" and c.get("enum_values"):
        p["enum"] = list(c["enum_values"])
    if c.get("max_length") and p.get("type") == "string":
        p["maxLength"] = int(c["max_length"])
    if c.get("description"):
        p["description"] = c["description"]
    if c.get("min") is not None and p.get("type") in ("integer", "number"):
        p["minimum"] = c["min"]
    if c.get("max") is not None and p.get("type") in ("integer", "number"):
        p["maximum"] = c["max"]
    if c.get("min_length") is not None and p.get("type") == "string":
        p["minLength"] = int(c["min_length"])
    if c.get("pattern") and p.get("type") == "string":
        p["pattern"] = c["pattern"]
    if c.get("server_set"):
        p["readOnly"] = True
    if c.get("write_roles"):
        p["x-write-roles"] = list(c["write_roles"])
    if c.get("default") is not None:
        p["default"] = c["default"]
    if c.get("nullable"):
        p = {"anyOf": [p, {"type": "null"}]}
    return p


SECRET_FIELDS = {"password_hash", "hashed_password"}


def is_secret(name: str) -> bool:
    return name in SECRET_FIELDS


def is_writable(c: dict[str, Any], mode: str) -> bool:
    """Whether clients send this column in a create ("create") or update ("update") body: not generated,
    not set by the server (read_only, workflow state, calculated) and, for updates, not create_only."""
    if c.get("generated") or c.get("server_set"):
        return False
    return not (mode == "update" and c.get("create_only"))


def openapi_schemas(s: Session, project: Project) -> dict[str, Any]:
    ents = _entities(s, project)
    by_name = {e.name: e for e in ents}
    schemas: dict[str, Any] = {}
    for e in ents:
        cols = columns(e, by_name)
        # Password hashes are never exposed; clients send a plain `password` that the service hashes.
        visible = [c for c in cols if not is_secret(c["name"])]
        writable = [c for c in visible if is_writable(c, "create")]
        updatable = [c for c in visible if is_writable(c, "update")]
        if any(is_secret(c["name"]) for c in cols):
            password = {
                "name": "password",
                "type": "string",
                "max_length": 128,
                "nullable": False,
                "description": "Plain-text password (min 8 characters); stored hashed",
            }
            writable.append(password)
            updatable.append(password)  # every backend lets an update set a new password
        cols = visible
        links = {
            m2m_ids_field(r): {
                "type": "array",
                "items": dict(OPENAPI_TYPES[by_name[r["target"]].id_type]),
                "description": f"Ids of the linked {r['target']} records",
            }
            for r in m2m_relations(e, by_name)
        }
        back = {
            inv["ids_field"]: {
                "type": "array",
                "items": dict(OPENAPI_TYPES[by_name[inv["source"]].id_type]),
                "readOnly": True,
                "description": f"Ids of the {inv['source']} records linking to this one "
                f"(set on {inv['source']})",
            }
            for inv in m2m_inverse(e, by_name)
        }
        read_props = {**{c["name"]: _prop(c) for c in cols}, **links, **back}
        schemas[f"{e.name}Read"] = {
            "type": "object",
            "description": e.description or f"A {e.name}.",
            "properties": read_props,
            "required": [c["name"] for c in cols if not c.get("nullable")] + list(links) + list(back),
        }
        schemas[f"{e.name}Create"] = {
            "type": "object",
            "properties": {**{c["name"]: _prop(c) for c in writable}, **links},
            "required": [c["name"] for c in writable if not c.get("nullable") and c.get("default") is None],
        }
        schemas[f"{e.name}Update"] = {
            "type": "object",
            "description": "Partial update; every field is optional.",
            "properties": {**{c["name"]: _prop(c) for c in updatable}, **links},
        }
        schemas[f"{e.name}List"] = {
            "type": "object",
            "properties": {
                "items": {"type": "array", "items": {"$ref": f"#/components/schemas/{e.name}Read"}},
                "total": {"type": "integer"},
                "limit": {"type": "integer"},
                "offset": {"type": "integer"},
            },
            "required": ["items", "total", "limit", "offset"],
        }
    return schemas
