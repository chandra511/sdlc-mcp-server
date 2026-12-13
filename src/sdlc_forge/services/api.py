"""API design: endpoints, CRUD scaffolding, OpenAPI 3.1 generation, API linting, contract drift."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import ApiEndpoint, Component, DataEntity, Project, Requirement, UserStory
from sdlc_forge.services import datamodel
from sdlc_forge.services.common import NotFoundError, get_by_key, to_dict

METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
_METHOD_ORDER = {m: i for i, m in enumerate(METHODS)}
_PATH_RE = re.compile(
    r"^/(?:[A-Za-z0-9._~-]+|\{[a-z][a-z0-9_]*\})(?:/(?:[A-Za-z0-9._~-]+|\{[a-z][a-z0-9_]*\}))*$"
)
_PARAM_RE = re.compile(r"\{([a-z][a-z0-9_]*)\}")
_VERBS = {"get", "create", "update", "delete", "list", "fetch", "remove", "add", "edit", "save", "do"}
_PUBLIC_OK = re.compile(r"auth|login|logout|register|signup|sign-up|token|password|health|ready|public", re.I)
_REF_RE = re.compile(r"^([A-Z][A-Za-z0-9]*)\.(read|list|create|update)$")
_DEFAULT_STATUS = {"GET": 200, "POST": 201, "PUT": 200, "PATCH": 200, "DELETE": 204}
API_DOC = "docs/api/openapi.yaml"
# Operational endpoints that are not versioned.
OPS_PATHS = {"/healthz", "/readyz", "/metrics"}


def _norm_path(path: str) -> str:
    path = "/" + path.strip().strip("/")
    return path


def _operation_id(method: str, path: str) -> str:
    parts = [p for p in path.split("/") if p and not re.fullmatch(r"api|v\d+", p)]
    words = []
    for p in parts:
        m = _PARAM_RE.fullmatch(p)
        words.append(f"by_{m.group(1)}" if m else re.sub(r"[^a-z0-9]+", "_", p.lower()))
    return "_".join([method.lower(), *words]).strip("_")[:120] or method.lower()


def endpoint_dict(ep: ApiEndpoint) -> dict[str, Any]:
    d = to_dict(ep)
    d["route"] = f"{ep.method} {ep.path}"
    return d


def upsert_endpoints(
    s: Session, project: Project, endpoints: list[dict[str, Any]], replace: bool
) -> dict[str, Any]:
    existing = {
        (e.method, e.path): e
        for e in s.scalars(select(ApiEndpoint).where(ApiEndpoint.project_id == project.id))
    }
    seen: set[tuple[str, str]] = set()
    created, updated = [], []
    for spec in endpoints:
        method = str(spec.get("method", "")).upper()
        if method not in METHODS:
            raise SDLCError(f"method must be one of {', '.join(METHODS)} (got {spec.get('method')!r})")
        path = _norm_path(str(spec.get("path", "")))
        if not _PATH_RE.match(path):
            raise SDLCError(f"invalid path {path!r}: use /segments and {{snake_case}} parameters")
        key = (method, path)
        if key in seen:
            raise SDLCError(f"{method} {path} is listed twice")
        seen.add(key)
        for k in spec.get("requirement_keys") or []:
            # requirement keys (REQ-001) or story keys (STORY-001): both trace an endpoint to the backlog
            get_by_key(s, UserStory if str(k).upper().startswith("STORY-") else Requirement, project, k)
        ep = existing.get(key)
        if ep is None:
            ep = ApiEndpoint(project_id=project.id, method=method, path=path)
            s.add(ep)
            created.append(f"{method} {path}")
        else:
            updated.append(f"{method} {path}")
        ep.operation_id = str(spec.get("operation_id") or _operation_id(method, path))
        ep.summary = str(spec.get("summary", "") or "")
        ep.description = str(spec.get("description", "") or "")
        ep.tags = list(spec.get("tags") or [])
        ep.component = spec.get("component")
        ep.auth_required = bool(spec.get("auth_required", True))
        ep.roles = list(spec.get("roles") or [])
        ep.request_body = spec.get("request_body")
        ep.response = spec.get("response")
        ep.query_params = [
            {
                "name": str(q["name"]),
                "type": str(q.get("type", "string")),
                "required": bool(q.get("required", False)),
                "description": str(q.get("description", "") or ""),
            }
            for q in spec.get("query_params") or []
        ]
        ep.status_codes = [int(c) for c in spec.get("status_codes") or []]
        ep.requirement_keys = [k.upper() for k in spec.get("requirement_keys") or []]
    removed = []
    if replace:
        for key, ep in existing.items():
            if key not in seen:
                s.delete(ep)
                removed.append(f"{key[0]} {key[1]}")
    s.flush()
    return {"created": created, "updated": updated, "removed": removed}


def crud_specs(
    s: Session,
    project: Project,
    *,
    entity: str,
    base_path: str | None,
    auth_required: bool,
    roles: list[str] | None,
    component: str | None,
    requirement_keys: list[str] | None,
    operations: list[str],
) -> list[dict[str, Any]]:
    ent = s.scalar(select(DataEntity).where(DataEntity.project_id == project.id, DataEntity.name == entity))
    if ent is None:
        raise NotFoundError(
            f"entity {entity!r} is not in the data model; define it with data_model_define first"
        )
    base = _norm_path(base_path or f"/api/v1/{ent.table_name.replace('_', '-')}")
    item = f"{base}/{{{datamodel.snake(entity)}_id}}"
    human = datamodel.snake(entity).replace("_", " ")
    article = "an" if human[:1] in "aeiou" else "a"
    plural = ent.table_name.replace("_", " ")
    common = {
        "tags": [plural.title()],
        "auth_required": auth_required,
        "roles": roles or [],
        "component": component,
        "requirement_keys": requirement_keys or [],
    }
    catalog: dict[str, dict[str, Any]] = {
        "list": {
            "method": "GET",
            "path": base,
            "summary": f"List {plural}",
            "response": f"{entity}.list",
            "query_params": [
                {"name": "limit", "type": "integer", "description": "Page size (default 50, max 200)"},
                {"name": "offset", "type": "integer", "description": "Items to skip"},
                {"name": "sort", "type": "string", "description": "Field to sort by; prefix '-' for desc"},
            ],
            "operation_id": f"list_{ent.table_name}",
        },
        "create": {
            "method": "POST",
            "path": base,
            "summary": f"Create {article} {human}",
            "request_body": f"{entity}.create",
            "response": f"{entity}.read",
            "operation_id": f"create_{datamodel.snake(entity)}",
        },
        "get": {
            "method": "GET",
            "path": item,
            "summary": f"Get {article} {human}",
            "response": f"{entity}.read",
            "operation_id": f"get_{datamodel.snake(entity)}",
        },
        "update": {
            "method": "PATCH",
            "path": item,
            "summary": f"Update {article} {human}",
            "request_body": f"{entity}.update",
            "response": f"{entity}.read",
            "operation_id": f"update_{datamodel.snake(entity)}",
        },
        "delete": {
            "method": "DELETE",
            "path": item,
            "summary": f"Delete {article} {human}",
            "operation_id": f"delete_{datamodel.snake(entity)}",
        },
    }
    bad = [o for o in operations if o not in catalog and o != "transitions"]
    if bad:
        raise SDLCError(f"unknown operation(s) {bad}; use {[*catalog, 'transitions']}")
    specs = [{**catalog[o], **common} for o in operations if o != "transitions"]
    workflow = (ent.rules or {}).get("workflow") if "transitions" in operations else None
    for t in (workflow or {}).get("transitions") or []:
        specs.append(
            {
                **common,
                "method": "POST",
                "path": f"{item}/transitions/{t['name'].replace('_', '-')}",
                "summary": f"{t.get('label') or t['name'].replace('_', ' ').capitalize()} ({human})",
                "description": (
                    f"Workflow action: moves {article} {human} from {' or '.join(t['from'])} to {t['to']}."
                    + (f" Allowed for: {', '.join(t['roles'])}." if t["roles"] else "")
                ),
                "response": f"{entity}.read",
                "status_codes": [200, 409],
                "auth_required": True,
                "roles": list(t["roles"]),
                "operation_id": f"{t['name']}_{datamodel.snake(entity)}",
            }
        )
    return specs


def remove_endpoint(s: Session, project: Project, method: str, path: str) -> dict[str, Any]:
    ep = s.scalar(
        select(ApiEndpoint).where(
            ApiEndpoint.project_id == project.id,
            ApiEndpoint.method == method.upper(),
            ApiEndpoint.path == _norm_path(path),
        )
    )
    if ep is None:
        raise NotFoundError(f"{method.upper()} {path} is not designed")
    s.delete(ep)
    s.flush()
    return {"removed": f"{method.upper()} {_norm_path(path)}"}


def _endpoints(s: Session, project: Project) -> list[ApiEndpoint]:
    eps = list(s.scalars(select(ApiEndpoint).where(ApiEndpoint.project_id == project.id)))
    return sorted(eps, key=lambda e: (e.path, _METHOD_ORDER.get(e.method, 9)))


def list_endpoints(s: Session, project: Project) -> list[dict[str, Any]]:
    return [endpoint_dict(e) for e in _endpoints(s, project)]


# ---- OpenAPI -----------------------------------------------------------------------


def _schema_ref(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, str):
        m = _REF_RE.match(value)
        if not m:
            return None
        suffix = {"read": "Read", "list": "List", "create": "Create", "update": "Update"}[m.group(2)]
        return {"$ref": f"#/components/schemas/{m.group(1)}{suffix}"}
    if isinstance(value, dict):
        return value
    return None


def build_openapi(s: Session, project: Project) -> dict[str, Any]:
    eps = _endpoints(s, project)
    schemas = datamodel.openapi_schemas(s, project)
    schemas["Error"] = {
        "type": "object",
        "properties": {"detail": {"type": "string"}},
        "required": ["detail"],
    }
    schemas["ValidationError"] = {
        "type": "object",
        "properties": {
            "detail": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "loc": {
                            "type": "array",
                            "items": {"anyOf": [{"type": "string"}, {"type": "integer"}]},
                        },
                        "msg": {"type": "string"},
                        "type": {"type": "string"},
                    },
                },
            }
        },
    }
    err = {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}
    # {task_id} -> the Task entity's id type
    id_types = {
        f"{datamodel.snake(e.name)}_id": e.id_type
        for e in s.scalars(select(DataEntity).where(DataEntity.project_id == project.id))
    }
    paths: dict[str, Any] = {}
    for ep in eps:
        op: dict[str, Any] = {"operationId": ep.operation_id, "summary": ep.summary or ep.operation_id}
        if ep.description:
            op["description"] = ep.description
        if ep.tags:
            op["tags"] = ep.tags
        params = [
            {
                "name": p,
                "in": "path",
                "required": True,
                "schema": dict(datamodel.OPENAPI_TYPES[id_types.get(p, "string")]),
            }
            for p in _PARAM_RE.findall(ep.path)
        ]
        for q in ep.query_params:
            schema = dict(datamodel.OPENAPI_TYPES.get(q["type"], {"type": "string"}))
            params.append(
                {
                    "name": q["name"],
                    "in": "query",
                    "required": q["required"],
                    "schema": schema,
                    **({"description": q["description"]} if q["description"] else {}),
                }
            )
        if params:
            op["parameters"] = params
        body = _schema_ref(ep.request_body)
        if body is not None:
            op["requestBody"] = {"required": True, "content": {"application/json": {"schema": body}}}
        code = str(ep.status_codes[0] if ep.status_codes else _DEFAULT_STATUS[ep.method])
        resp_schema = _schema_ref(ep.response)
        ok: dict[str, Any] = {"description": "Success"}
        if resp_schema is not None and code != "204":
            ok["content"] = {"application/json": {"schema": resp_schema}}
        responses: dict[str, Any] = {code: ok}
        for extra in ep.status_codes[1:]:
            responses[str(extra)] = {"description": "See description", "content": err}
        if ep.auth_required:
            responses.setdefault("401", {"description": "Not authenticated", "content": err})
            op["security"] = [{"bearerAuth": []}]
        else:
            op["security"] = []
        if ep.roles:
            responses.setdefault(
                "403", {"description": f"Requires role: {', '.join(ep.roles)}", "content": err}
            )
            op["x-roles"] = ep.roles
        if _PARAM_RE.search(ep.path):
            responses.setdefault("404", {"description": "Not found", "content": err})
        if body is not None or ep.query_params:
            responses.setdefault(
                "422",
                {
                    "description": "Validation error",
                    "content": {
                        "application/json": {"schema": {"$ref": "#/components/schemas/ValidationError"}}
                    },
                },
            )
        op["responses"] = dict(sorted(responses.items()))
        if ep.requirement_keys:
            op["x-requirements"] = ep.requirement_keys
        paths.setdefault(ep.path, {})[ep.method.lower()] = op
    return {
        "openapi": "3.1.0",
        "info": {
            "title": f"{project.name} API",
            "version": project.version,
            "description": project.description or project.vision or "",
        },
        "servers": [{"url": "http://localhost:8000", "description": "local"}],
        "paths": paths,
        "components": {
            "schemas": schemas,
            "securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}},
        },
        "security": [{"bearerAuth": []}],
    }


def write_openapi(s: Session, workspace: Workspace, project: Project, *, dry_run: bool) -> dict[str, Any]:
    spec = build_openapi(s, project)
    text = "# Generated by SDLC Forge from the API design. Edit the design with api_design, not this file.\n"
    text += yaml.safe_dump(spec, sort_keys=False, allow_unicode=True, width=110)
    res = workspace.write_text(workspace.project_path(project.slug, API_DOC), text, dry_run=dry_run)
    return {
        "path": res.path,
        "written": res.written,
        "changed": res.changed,
        "paths": len(spec["paths"]),
        "operations": sum(len(v) for v in spec["paths"].values()),
        "diff": res.diff if dry_run else None,
    }


# ---- lint ----------------------------------------------------------------------------


def _issue(sev: str, rule: str, route: str | None, msg: str) -> dict[str, Any]:
    return {"severity": sev, "rule": rule, "route": route, "message": msg}


def lint(s: Session, project: Project) -> dict[str, Any]:
    eps = _endpoints(s, project)
    entities = {e.name for e in s.scalars(select(DataEntity).where(DataEntity.project_id == project.id))}
    components = {c.name for c in s.scalars(select(Component).where(Component.project_id == project.id))}
    issues: list[dict[str, Any]] = []
    if not eps:
        issues.append(_issue("error", "no-endpoints", None, "no API endpoints designed"))
    ops: dict[str, str] = {}
    for ep in eps:
        route = f"{ep.method} {ep.path}"
        if ep.operation_id in ops:
            issues.append(
                _issue(
                    "error",
                    "duplicate-operation-id",
                    route,
                    f"operation_id {ep.operation_id!r} is also used by {ops[ep.operation_id]}",
                )
            )
        ops[ep.operation_id] = route
        for field_name, value in (("request_body", ep.request_body), ("response", ep.response)):
            if isinstance(value, str):
                m = _REF_RE.match(value)
                if not m:
                    issues.append(
                        _issue(
                            "error",
                            "bad-schema-ref",
                            route,
                            f"{field_name} {value!r} must look like 'Entity.read|list|create|update' "
                            "or be an inline JSON schema",
                        )
                    )
                elif m.group(1) not in entities:
                    issues.append(
                        _issue(
                            "error",
                            "unknown-entity",
                            route,
                            f"{field_name} refers to undefined entity {m.group(1)!r}",
                        )
                    )
        if ep.method in ("GET", "DELETE") and ep.request_body is not None:
            issues.append(
                _issue("error", "body-not-allowed", route, f"{ep.method} must not have a request body")
            )
        # workflow actions (POST .../transitions/<action>) carry no body by design
        if (
            ep.method in ("POST", "PUT", "PATCH")
            and ep.request_body is None
            and "/transitions/" not in ep.path
        ):
            issues.append(
                _issue("warning", "missing-body", route, f"{ep.method} usually needs a request body")
            )
        if ep.method == "GET" and ep.response is None:
            issues.append(_issue("warning", "missing-response", route, "GET has no response schema"))
        if not re.match(r"^/api/v\d+(/|$)", ep.path) and ep.path not in OPS_PATHS:
            issues.append(_issue("warning", "no-version-prefix", route, "path should start with /api/v<N>"))
        statics = [p for p in ep.path.split("/") if p and not _PARAM_RE.fullmatch(p)]
        if any(re.search(r"[A-Z_]", p) for p in statics):
            issues.append(_issue("warning", "path-case", route, "use lowercase kebab-case path segments"))
        # Split "getStuff" / "create-order" / "do_sync" into words; flag a leading verb.
        first_words = [re.split(r"[-_.~]|(?<=[a-z0-9])(?=[A-Z])", p)[0].lower() for p in statics]
        if any(w in _VERBS for w in first_words):
            issues.append(
                _issue(
                    "warning",
                    "verb-in-path",
                    route,
                    "paths should name resources; the HTTP method is the verb",
                )
            )
        if ep.path != "/" and ep.path.endswith("/"):
            issues.append(_issue("warning", "trailing-slash", route, "remove the trailing slash"))
        if not ep.summary:
            issues.append(_issue("warning", "missing-summary", route, "add a summary"))
        if not ep.auth_required and ep.method != "GET" and not _PUBLIC_OK.search(ep.path):
            issues.append(
                _issue(
                    "warning",
                    "public-write",
                    route,
                    "unauthenticated write endpoint; confirm this is intended",
                )
            )
        if ep.component and ep.component not in components:
            issues.append(
                _issue(
                    "warning",
                    "unknown-component",
                    route,
                    f"component {ep.component!r} is not in the architecture",
                )
            )
        if not ep.requirement_keys:
            issues.append(_issue("info", "no-requirement", route, "not linked to a requirement"))
    counts = {sev: sum(1 for i in issues if i["severity"] == sev) for sev in ("error", "warning", "info")}
    return {"valid": counts["error"] == 0, "counts": counts, "endpoints": len(eps), "issues": issues}


# ---- contract drift against backend code -------------------------------------------

_ROUTE_DECORATOR = re.compile(r"@(\w+)\.(get|post|put|patch|delete)\(\s*[rf]?[\"']([^\"']*)[\"']")
_ROUTER_PREFIX = re.compile(r"(\w+)\s*=\s*APIRouter\([^)]*prefix\s*=\s*[\"']([^\"']*)[\"']", re.S)
_INCLUDE_PREFIX = re.compile(r"include_router\(\s*[\w.]+\s*,[^)]*prefix\s*=\s*[\"']([^\"']*)[\"']", re.S)


def _shape(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "{}", "/" + path.strip("/"))


_SKIP_PARTS = {".venv", "venv", "node_modules", "migrations", "__pycache__", "dist", "tests"}


def scan_routes(root: Path, route_scan: tuple[str, str] | None = None) -> list[dict[str, str]]:
    """Route registrations found by a static scan: ``route_scan`` is the backend pack's (glob, regex with
    groups router, method, path); the default finds FastAPI-style ``@router.get("/path"`` decorators."""
    pattern, regex = route_scan or ("**/*.py", _ROUTE_DECORATOR.pattern)
    decorator = re.compile(regex)
    found = []
    for py in sorted(root.glob(pattern)):
        if any(part in _SKIP_PARTS for part in py.relative_to(root).parts):
            continue
        try:
            text = py.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        prefixes = dict(_ROUTER_PREFIX.findall(text))
        for var, method, path in decorator.findall(text):
            full = prefixes.get(var, "") + path
            found.append(
                {
                    "method": method.upper(),
                    "path": "/" + full.strip("/"),
                    "file": py.relative_to(root).as_posix(),
                }
            )
    include = []
    for py in root.rglob("*.py"):
        if ".venv" in py.parts:
            continue
        include += _INCLUDE_PREFIX.findall(py.read_text(encoding="utf-8", errors="replace"))
    for f in found:
        f["include_prefixes"] = ",".join(sorted(set(include)))
    return found


def drift(s: Session, workspace: Workspace, project: Project) -> dict[str, Any]:
    backend = workspace.project_path(project.slug, "backend")
    if not backend.is_dir():
        return {
            "status": "no-backend",
            "note": "No backend/ folder yet; drift is checked once code exists (Phase 3).",
        }
    from sdlc_forge.services import packs

    impl = scan_routes(backend, packs.backend_pack(project).route_scan)
    prefixes = {p for f in impl for p in f["include_prefixes"].split(",") if p}
    impl_shapes: dict[tuple[str, str], str] = {}
    for f in impl:
        candidates = {_shape(f["path"])} | {_shape(p + f["path"]) for p in prefixes}
        for c in candidates:
            impl_shapes[(f["method"], c)] = f["file"]
    designed = {(e.method, _shape(e.path)): f"{e.method} {e.path}" for e in _endpoints(s, project)}
    missing = sorted(v for k, v in designed.items() if k not in impl_shapes)
    designed_keys = set(designed)
    undocumented = sorted(
        {
            f"{f['method']} {f['path']} ({f['file']})"
            for f in impl
            if not (
                {(f["method"], _shape(f["path"]))} | {(f["method"], _shape(p + f["path"])) for p in prefixes}
            )
            & designed_keys
        }
    )
    return {
        "status": "in-sync" if not missing and not undocumented else "drift",
        "designed_not_implemented": missing,
        "implemented_not_designed": undocumented,
        "implemented_routes": len(impl),
        "note": "Static scan of FastAPI decorators and router prefixes; dynamic routes are not detected.",
    }
