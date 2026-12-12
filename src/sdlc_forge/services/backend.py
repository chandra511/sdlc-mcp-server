"""Generated backend: scaffold, generate code from the design, auth, install, test, run, contract check.

The framework-specific parts (templates, code builders, run and migration commands) live in the project's
backend pack (services.packs); this module validates the design and drives the pack."""

from __future__ import annotations

import json
import re
import secrets
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.core.codegen import CodeWriter, GenFile
from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.processes import ProcessManager
from sdlc_forge.core.runner import Runner
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import ApiEndpoint, DataEntity, Environment, Project
from sdlc_forge.services import api, datamodel, packs
from sdlc_forge.services import codegen_python as cg
from sdlc_forge.services.packs import BackendPack, Command

BACKEND = "backend"
HEALTH_ENDPOINTS = [
    {
        "method": "GET",
        "path": "/healthz",
        "summary": "Liveness probe",
        "operation_id": "get_healthz",
        "auth_required": False,
        "tags": ["Health"],
        "response": {"type": "object", "properties": {"status": {"type": "string"}}},
    },
    {
        "method": "GET",
        "path": "/readyz",
        "summary": "Readiness probe (checks the database)",
        "operation_id": "get_readyz",
        "auth_required": False,
        "tags": ["Health"],
        "response": {
            "type": "object",
            "properties": {"status": {"type": "string"}, "database": {"type": "string"}},
        },
    },
    {
        "method": "GET",
        "path": "/metrics",
        "summary": "Prometheus metrics",
        "operation_id": "get_metrics",
        "auth_required": False,
        "tags": ["Health"],
        "response": {"type": "string"},
    },
]


# ---- project state helpers ------------------------------------------------------------


def backend_state(project: Project) -> dict[str, Any]:
    return dict((project.stack or {}).get("backend") or {})


def set_backend_state(project: Project, **changes: Any) -> dict[str, Any]:
    stack = dict(project.stack or {})
    be = dict(stack.get("backend") or {})
    be.update(changes)
    stack["backend"] = be
    project.stack = stack  # reassign so SQLAlchemy sees the JSON change
    return be


def require_scaffold(project: Project) -> dict[str, Any]:
    be = backend_state(project)
    if not be.get("scaffolded"):
        raise SDLCError("the backend is not scaffolded yet; run backend_scaffold first")
    return be


def pack(project: Project) -> BackendPack:
    """The backend pack (framework) of a project."""
    return packs.backend_pack(project)


def backend_dir(workspace: Workspace, project: Project) -> Path:
    return workspace.project_path(project.slug, BACKEND)


def dev_database_url(engine: str, slug: str, password: str | None = None) -> str:
    if engine == "sqlite":
        return "sqlite:///./dev.db"
    user = re.sub(r"\W", "_", slug)
    return f"postgresql+psycopg://{user}:{password or 'change-me'}@localhost:5432/{user}"


# ---- context ---------------------------------------------------------------------------


def _entities(s: Session, project: Project) -> list[DataEntity]:
    return list(
        s.scalars(select(DataEntity).where(DataEntity.project_id == project.id).order_by(DataEntity.name))
    )


def _endpoints(s: Session, project: Project) -> list[ApiEndpoint]:
    return list(s.scalars(select(ApiEndpoint).where(ApiEndpoint.project_id == project.id)))


def _user_entity(entities: list[DataEntity]) -> DataEntity | None:
    return next((e for e in entities if e.name == "User"), None)


def _ctx(project: Project, entities: list[DataEntity]) -> dict[str, Any]:
    be = backend_state(project)
    url = be.get("dev_database_url") or dev_database_url(be.get("db_engine", "sqlite"), project.slug)
    ctx = pack(project).context(project, entities, default_db_url=url)
    ctx.setdefault("auth", be.get("auth") == "jwt")
    ctx.setdefault("default_db_url", url)
    ctx["features"] = packs.feature_flags(be)
    return ctx


def _static(project: Project, ctx: dict[str, Any]) -> list[GenFile]:
    """The framework files plus the files of the enabled add-ons."""
    bp = pack(project)
    return list({f.path: f for f in bp.static_files(ctx) + bp.addon_files(ctx)}.values())


def _write_dev_env(workspace: Workspace, project: Project, ctx: dict[str, Any]) -> str | None:
    """backend/.env for local development (gitignored), written once."""
    path = workspace.project_path(project.slug, f"{BACKEND}/.env")
    if path.exists():
        return None
    lines = ["ENVIRONMENT=dev", f"DATABASE_URL={ctx['default_db_url']}", "LOG_LEVEL=INFO"]
    if ctx["auth"]:
        lines.append(f"SECRET_KEY={secrets.token_urlsafe(48)}")
    workspace.write_text(path, "\n".join(lines) + "\n")
    return workspace.relative(path)


# ---- scaffold & generate ----------------------------------------------------------------


def scaffold(
    s: Session, workspace: Workspace, project: Project, *, db_engine: str, dry_run: bool, force: bool
) -> dict[str, Any]:
    if db_engine not in ("sqlite", "postgresql"):
        raise SDLCError("db_engine must be 'sqlite' or 'postgresql'")
    be = backend_state(project)
    if be.get("scaffolded") and be.get("db_engine") != db_engine:
        raise SDLCError(f"backend already uses {be.get('db_engine')}; change it with db_configure")
    password = be.get("dev_db_password") or secrets.token_urlsafe(18)
    url = dev_database_url(db_engine, project.slug, password)
    if not dry_run:
        set_backend_state(
            project,
            framework=pack(project).framework,
            db_engine=db_engine,
            dev_database_url=url,
            dev_db_password=password if db_engine == "postgresql" else None,
        )
        _sync_dev_environment(s, project, url)
        api.upsert_endpoints(s, project, HEALTH_ENDPOINTS, replace=False)
    entities = _entities(s, project)
    ctx = _ctx(project, entities)
    ctx["default_db_url"] = url if db_engine == "sqlite" else dev_database_url(db_engine, project.slug)
    files = _static(project, ctx)
    if db_engine == "postgresql":
        files.append(GenFile("deploy/compose.dev.yaml", _compose_dev(project, password), "owned"))
    report = CodeWriter(workspace, project.slug).write(files, dry_run=dry_run, force=force)
    out: dict[str, Any] = {"files": report.as_dict(include_diffs=dry_run)}
    if not dry_run:
        set_backend_state(project, scaffolded=True)
        ctx["default_db_url"] = url
        env_file = _write_dev_env(workspace, project, ctx)
        out["dev_env_file"] = env_file
        if entities:
            try:
                out["generate"] = generate(s, workspace, project, dry_run=False, force=force)
            except SDLCError as exc:
                out["generate_skipped"] = str(exc)
    out["next_steps"] = [
        "Define the data model and API (data_model_define, api_crud_design) if not done yet",
        "backend_add_auth if any endpoint needs authentication",
        "backend_generate, backend_install, db_migration_create, backend_test",
    ]
    return out


def _sync_dev_environment(s: Session, project: Project, url: str) -> None:
    env = s.scalar(select(Environment).where(Environment.project_id == project.id, Environment.name == "dev"))
    if env is not None:
        cfg = dict(env.config or {})
        cfg["database_url_source"] = "backend/.env"
        cfg["database_engine"] = "sqlite" if url.startswith("sqlite") else "postgresql"
        env.config = cfg


def _compose_dev(project: Project, password: str) -> str:
    user = re.sub(r"\W", "_", project.slug)
    return (
        "# Local development database. Start it with: docker compose -f deploy/compose.dev.yaml up -d\n"
        "# The password is for local development only; real environments get secrets from the vault.\n"
        "services:\n"
        "  db:\n"
        "    image: postgres:16-alpine\n"
        "    environment:\n"
        f"      POSTGRES_USER: {user}\n"
        f"      POSTGRES_DB: {user}\n"
        "      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:-" + password + "}\n"
        "    ports:\n"
        '      - "127.0.0.1:5432:5432"\n'
        "    volumes:\n"
        "      - db-data:/var/lib/postgresql/data\n"
        "    healthcheck:\n"
        f'      test: ["CMD-SHELL", "pg_isready -U {user} -d {user}"]\n'
        "      interval: 5s\n"
        "      timeout: 3s\n"
        "      retries: 10\n"
        "volumes:\n"
        "  db-data:\n"
    )


def generate(
    s: Session, workspace: Workspace, project: Project, *, dry_run: bool, force: bool
) -> dict[str, Any]:
    require_scaffold(project)
    entities = _entities(s, project)
    if not entities:
        raise SDLCError("the data model is empty; define entities with data_model_define first")
    report = datamodel.validate(s, project)
    errors = [i for i in report["issues"] if i["severity"] == "error"]
    if errors:
        raise SDLCError(
            "fix the data model first: " + "; ".join(f"{i['entity']}: {i['message']}" for i in errors[:5])
        )
    try:
        cg.required_fk_order(entities)
    except ValueError as exc:
        raise SDLCError(f"required references form a cycle ({exc}); make one of them optional") from exc
    be = backend_state(project)
    auth = be.get("auth") == "jwt"
    if not dry_run:
        designed = {(e.method, e.path) for e in _endpoints(s, project)}
        missing = [e for e in HEALTH_ENDPOINTS if (e["method"], e["path"]) not in designed]
        if missing:
            api.upsert_endpoints(s, project, missing, replace=False)
    endpoints = _endpoints(s, project)
    lint = api.lint(s, project)
    api_errors = [i for i in lint["issues"] if i["severity"] == "error"]
    if api_errors:
        raise SDLCError(
            "fix the API design first: " + "; ".join(f"{i['route']}: {i['message']}" for i in api_errors[:5])
        )
    protected = [
        f"{e.method} {e.path}"
        for e in endpoints
        if (e.auth_required or e.roles)
        and e.path not in cg.HEALTH_PATHS
        and not (auth and e.operation_id in cg.AUTH_OPS)
    ]
    if protected and not auth:
        raise SDLCError(
            f"{len(protected)} designed endpoint(s) require authentication (e.g. {protected[0]}); "
            "run backend_add_auth first, or mark them auth_required=false"
        )
    user = _user_entity(entities)
    role_field = next((f for f in user.fields if f["name"] == "role"), None) if user else None
    all_roles = sorted({r for e in endpoints for r in e.roles})
    if all_roles:
        values = set((role_field or {}).get("enum_values") or [])
        unknown_roles = [r for r in all_roles if r not in values]
        if unknown_roles:
            raise SDLCError(
                f"endpoint roles {unknown_roles} are not values of User.role; add them to the enum"
            )

    classified = cg.classify(endpoints, entities, auth)
    role_default = None
    if role_field:
        role_default = role_field.get("default") or (role_field.get("enum_values") or [None])[0]
    bp = pack(project)
    design = packs.Design(
        project=project,
        entities=entities,
        endpoints=endpoints,
        classified=classified,
        auth=auth,
        role_default=role_default,
    )
    # design_files() may replace a static placeholder (same path): the later file wins
    files = list(
        {f.path: f for f in _static(project, _ctx(project, entities)) + bp.design_files(design)}.values()
    )

    writer = CodeWriter(workspace, project.slug)
    rep = writer.write(files, dry_run=dry_run, force=force)
    custom_result = bp.write_custom(workspace, project, classified.custom, entities, dry_run=dry_run)
    out = rep.as_dict(include_diffs=dry_run)
    out["framework"] = bp.framework
    out["endpoints"] = {
        "crud": {name: [k for k, _ in r.all()] for name, r in classified.crud.items()},
        "auth": [e.operation_id for e in classified.auth],
        "health": [e.path for e in classified.health],
        "custom_stubs": [f"{e.method} {e.path}" for e in classified.custom],
    }
    out["custom"] = custom_result
    if not dry_run:
        set_backend_state(project, generated=True)
    out["ownership"] = {
        name: {"owner_column": col, "bypass_roles": roles}
        for name, (col, roles) in bp.ownership_rules(design).items()
    }
    out["note"] = bp.generate_note()
    return out


# ---- auth ---------------------------------------------------------------------------------

AUTH_ENDPOINTS = [
    {
        "method": "POST",
        "path": "/api/v1/auth/register",
        "operation_id": "auth_register",
        "summary": "Register an account",
        "auth_required": False,
        "tags": ["Auth"],
        "response": "User.read",
        "status_codes": [201, 409],
        "request_body": {
            "type": "object",
            "required": ["email", "password"],
            "properties": {
                "email": {"type": "string", "format": "email"},
                "password": {"type": "string", "minLength": 8, "maxLength": 128},
            },
        },
    },
    {
        "method": "POST",
        "path": "/api/v1/auth/login",
        "operation_id": "auth_login",
        "summary": "Log in",
        "auth_required": False,
        "tags": ["Auth"],
        "status_codes": [200, 401, 429],
        "request_body": {
            "type": "object",
            "required": ["email", "password"],
            "properties": {"email": {"type": "string", "format": "email"}, "password": {"type": "string"}},
        },
        "response": {
            "type": "object",
            "properties": {
                "access_token": {"type": "string"},
                "refresh_token": {"type": "string"},
                "token_type": {"type": "string"},
                "expires_in": {"type": "integer"},
            },
        },
    },
    {
        "method": "POST",
        "path": "/api/v1/auth/refresh",
        "operation_id": "auth_refresh",
        "summary": "Refresh tokens",
        "auth_required": False,
        "tags": ["Auth"],
        "status_codes": [200, 401],
        "request_body": {
            "type": "object",
            "required": ["refresh_token"],
            "properties": {"refresh_token": {"type": "string"}},
        },
        "response": {
            "type": "object",
            "properties": {"access_token": {"type": "string"}, "refresh_token": {"type": "string"}},
        },
    },
    {
        "method": "GET",
        "path": "/api/v1/auth/me",
        "operation_id": "auth_me",
        "summary": "Current user",
        "auth_required": True,
        "tags": ["Auth"],
        "response": "User.read",
    },
]


def add_auth(
    s: Session,
    workspace: Workspace,
    project: Project,
    *,
    roles: list[str] | None,
    default_role: str | None,
    dry_run: bool,
    force: bool,
) -> dict[str, Any]:
    require_scaffold(project)
    entities = _entities(s, project)
    user = _user_entity(entities)
    design_roles = sorted({r for e in _endpoints(s, project) for r in e.roles} | set(roles or []))
    changes: list[str] = []
    if user is None:
        values = sorted({"user", *design_roles})
        fields: list[dict[str, Any]] = [
            {"name": "email", "type": "email", "unique": True, "description": "Login name"},
            {"name": "password_hash", "type": "string", "max_length": 255},
            {"name": "full_name", "type": "string", "max_length": 200, "nullable": True},
            {"name": "role", "type": "enum", "enum_values": values, "default": default_role or "user"},
            {"name": "is_active", "type": "boolean", "default": True},
        ]
        datamodel.upsert_entities(
            s,
            project,
            [{"name": "User", "description": "An account that can sign in.", "fields": fields}],
            replace=False,
        )
        changes.append("added entity User (email, password_hash, full_name, role, is_active)")
    else:
        fields = [dict(f) for f in user.fields]
        names = {f["name"] for f in fields}
        if "email" not in names:
            fields.append(datamodel._norm_field({"name": "email", "type": "email", "unique": True}))
            changes.append("added User.email")
        if not names & datamodel.SECRET_FIELDS:
            fields.append(
                datamodel._norm_field({"name": "password_hash", "type": "string", "max_length": 255})
            )
            changes.append("added User.password_hash")
        if "is_active" not in names:
            fields.append(datamodel._norm_field({"name": "is_active", "type": "boolean", "default": True}))
            changes.append("added User.is_active")
        role = next((f for f in fields if f["name"] == "role"), None)
        if design_roles:
            if role is None:
                fields.append(
                    datamodel._norm_field(
                        {
                            "name": "role",
                            "type": "enum",
                            "enum_values": sorted({"user", *design_roles}),
                            "default": default_role or "user",
                        }
                    )
                )
                changes.append("added User.role")
            else:
                missing = [r for r in design_roles if r not in role["enum_values"]]
                if missing:
                    role["enum_values"] = [*role["enum_values"], *missing]
                    changes.append(f"added roles {missing} to User.role")
        email = next(f for f in fields if f["name"] == "email")
        if email["type"] != "email" or not email["unique"]:
            email["type"], email["unique"] = "email", True
            changes.append("made User.email a unique email field")
        user.fields = fields
        s.flush()
    api.upsert_endpoints(s, project, AUTH_ENDPOINTS, replace=False)
    set_backend_state(project, auth="jwt")
    out: dict[str, Any] = {"data_model_changes": changes, "endpoints": [e["path"] for e in AUTH_ENDPOINTS]}
    api.write_openapi(s, workspace, project, dry_run=dry_run)
    out["generate"] = generate(s, workspace, project, dry_run=dry_run, force=force)
    env_path = workspace.project_path(project.slug, f"{BACKEND}/.env")
    if env_path.exists() and "SECRET_KEY=" not in env_path.read_text(encoding="utf-8") and not dry_run:
        workspace.write_text(
            env_path, env_path.read_text(encoding="utf-8") + f"SECRET_KEY={secrets.token_urlsafe(48)}\n"
        )
        out["dev_env"] = "added a random SECRET_KEY to backend/.env"
    out["security_notes"] = [
        "Passwords: argon2id. Tokens: HS256 JWT, 15-minute access and 7-day refresh tokens.",
        "Login lockout after 5 failures for 15 minutes: in memory per process by default; set REDIS_URL to "
        "share it between replicas.",
        "Registration creates users with the default role; roles are never taken from the request.",
        "Set SECRET_KEY (32+ random characters) in every non-dev environment.",
    ]
    return out


ADDON_INFO: dict[str, dict[str, Any]] = {
    "jobs": {
        "fastapi": "ARQ: app/jobs (enqueue), app/jobs/tasks.py (your tasks), app/worker.py",
        "django": "Celery: app/celery.py, app/jobs (enqueue), app/jobs/tasks.py (your tasks)",
        "express": "BullMQ: src/jobs/index.ts (enqueue), src/jobs/tasks.ts (your tasks), src/worker.ts",
        "env": ["REDIS_URL", "JOBS_EAGER"],
        "note": "Without REDIS_URL (development, tests) enqueue runs the task at once in the same process; "
        "with it the task goes to Redis and the worker runs it.",
    },
    "cache": {
        "fastapi": "app/core/cache.py: cache.get/set/delete and the @cached decorator (Redis or in memory)",
        "django": "Django's cache framework (CACHES): RedisCache with REDIS_URL, LocMemCache without",
        "express": "src/core/cache.ts: cache.get/set/del and cached() (ioredis or in memory)",
        "env": ["REDIS_URL", "CACHE_DEFAULT_TTL"],
        "note": "Without REDIS_URL the cache is in memory per process.",
    },
    "email": {
        "fastapi": "app/core/email.py: send_email() over SMTP (smtplib), console or memory backends",
        "django": "app/core/email.py: send_email() on Django's mail framework (EMAIL_* settings)",
        "express": "src/core/email.ts: sendEmail() with nodemailer (SMTP), console or memory backends",
        "env": [
            "EMAIL_BACKEND",
            "EMAIL_FROM",
            "SMTP_HOST",
            "SMTP_PORT",
            "SMTP_USER",
            "SMTP_PASSWORD",
            "SMTP_STARTTLS",
        ],
        "note": "EMAIL_BACKEND is console by default (messages are logged, not sent); set it to smtp and "
        "the SMTP_* values in staging and prod (SMTP_PASSWORD as a secret).",
    },
    "storage": {
        "fastapi": "app/core/storage.py: storage.save/read/delete/exists/url (local folder or S3)",
        "django": "Django STORAGES (FileSystemStorage or django-storages S3) and app/core/storage.py",
        "express": "src/core/storage.ts: storage.save/read/remove/exists/url (local folder or S3)",
        "env": [
            "STORAGE_BACKEND",
            "STORAGE_DIR",
            "S3_BUCKET",
            "S3_ENDPOINT_URL",
            "S3_REGION",
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
        ],
        "note": "Keys are validated (no absolute paths or ..). S3_ENDPOINT_URL points at any S3-compatible "
        "store, e.g. MinIO; AWS_SECRET_ACCESS_KEY belongs in the secret store.",
    },
}


def add_feature(
    s: Session,
    workspace: Workspace,
    project: Project,
    feature: str,
    *,
    options: dict[str, Any] | None = None,
    dry_run: bool,
    force: bool,
) -> dict[str, Any]:
    """Enable one backend add-on (packs.ADDONS) and write its files; regenerates the framework files that
    mention it (dependencies, settings, .env.example, Dockerfile)."""
    if feature not in packs.ADDONS:
        raise SDLCError(f"unknown add-on {feature!r}; one of {list(packs.ADDONS)}")
    be = require_scaffold(project)
    value: Any = True
    if feature == "storage":
        backend = (options or {}).get("backend", "local")
        if backend not in packs.STORAGE_BACKENDS:
            raise SDLCError(f"storage backend must be one of {list(packs.STORAGE_BACKENDS)}")
        value = {"backend": backend}
    features = dict(be.get("features") or {})
    already = features.get(feature) == value
    features[feature] = value
    previous = be.get("features")
    set_backend_state(project, features=features)
    bp = pack(project)
    try:
        if _entities(s, project):
            # with a design, regenerate everything: the static files include placeholders (record
            # ownership rules) that only the design files fill in
            files_out: dict[str, Any] = generate(s, workspace, project, dry_run=dry_run, force=force)
        else:
            files = _static(project, _ctx(project, []))
            report = CodeWriter(workspace, project.slug).write(files, dry_run=dry_run, force=force)
            files_out = report.as_dict(include_diffs=dry_run)
    finally:
        if dry_run:
            set_backend_state(project, features=previous)
    info = ADDON_INFO[feature]
    out: dict[str, Any] = {
        "feature": feature,
        "framework": bp.framework,
        "already_enabled": already,
        "enabled": sorted(k for k in packs.ADDONS if features.get(k)),
        "what": info[bp.framework],
        "settings": info["env"],
        "note": info["note"],
        "files": files_out,
    }
    if feature == "storage":
        out["backend"] = value["backend"]
    steps = ["backend_install (new dependencies)", "backend_test (the add-on's tests run with the suite)"]
    if feature in ("jobs", "cache") or (feature == "storage" and value["backend"] == "local"):
        steps.append(
            "compose_generate: compose environments get "
            + {
                "jobs": "a redis service and a worker service running " + " ".join(bp.worker_command),
                "cache": "a redis service",
                "storage": "an uploads volume for the local storage folder",
            }[feature]
        )
    steps.append(
        "config_set / secret_set for the settings above in staging and prod; Kubernetes and cloud "
        "environments are not given Redis or a worker: point REDIS_URL at a managed Redis and run the "
        "worker command as its own deployment"
        if feature in ("jobs", "cache")
        else "config_set / secret_set for the settings above in staging and prod"
    )
    out["next_steps"] = steps
    return out


def add_resource(
    s: Session,
    workspace: Workspace,
    project: Project,
    *,
    entity: str,
    operations: list[str],
    auth_required: bool,
    roles: list[str] | None,
    requirement_keys: list[str] | None,
) -> dict[str, Any]:
    require_scaffold(project)
    existing = {(e.method, e.path) for e in _endpoints(s, project)}
    specs = api.crud_specs(
        s,
        project,
        entity=entity,
        base_path=None,
        auth_required=auth_required,
        roles=roles,
        component=None,
        requirement_keys=requirement_keys,
        operations=operations,
    )
    new = [sp for sp in specs if (sp["method"], sp["path"]) not in existing]
    design = api.upsert_endpoints(s, project, new, replace=False) if new else {"created": []}
    api.write_openapi(s, workspace, project, dry_run=False)
    return {
        "designed": design["created"],
        "already_designed": len(specs) - len(new),
        "generate": generate(s, workspace, project, dry_run=False, force=False),
    }


# ---- install / test / run ----------------------------------------------------------------


async def install(workspace: Workspace, runner: Runner, project: Project, *, upgrade: bool) -> dict[str, Any]:
    require_scaffold(project)
    return await pack(project).install(runner, backend_dir(workspace, project), upgrade=upgrade)


def _brief(res: Any) -> dict[str, Any]:
    tail = (res.stdout + "\n" + res.stderr).strip().splitlines()[-15:]
    return {
        "ok": res.ok,
        "exit_code": res.exit_code,
        "duration_seconds": round(res.duration_seconds, 1),
        "timed_out": res.timed_out,
        "output_tail": tail,
        "run_id": res.run_id,
    }


def require_runtime(workspace: Workspace, project: Project) -> str:
    """The program that runs the backend's code (venv python, node); raises until backend_install ran."""
    runtime = pack(project).runtime(backend_dir(workspace, project))
    if runtime is None:
        raise SDLCError("backend dependencies are not installed; run backend_install first")
    return runtime


def argv(workspace: Workspace, project: Project, cmd: Command) -> list[str]:
    """The full command line of a pack Command."""
    if cmd.program:
        return [cmd.program, *cmd.args]
    return [require_runtime(workspace, project), *cmd.args]


async def run_command(
    workspace: Workspace,
    runner: Runner,
    project: Project,
    cmd: Command,
    *,
    timeout: float = 300,
    confirmed: bool = False,
) -> Any:
    """Run a pack Command in backend/ through the runner (allowlist, timeouts, redaction, audit log)."""
    return await runner.run(
        argv(workspace, project, cmd),
        cwd=backend_dir(workspace, project),
        timeout=timeout,
        confirmed=confirmed,
        env=cmd.env or None,
    )


async def run_script(
    workspace: Workspace,
    runner: Runner,
    project: Project,
    name: str,
    content: str,
    *args: str,
    timeout: float,
) -> Any:
    """Write one of SDLC Forge's helper scripts to .sdlc/scripts/ and run it with the pack's runtime."""
    bp = pack(project)
    script = workspace.project_path(project.slug, f".sdlc/scripts/{name}{bp.script_suffix}")
    workspace.write_text(script, content)
    return await run_command(
        workspace, runner, project, Command(bp.script_args(str(script), *args)), timeout=timeout
    )


def parse_junit(path: Path) -> dict[str, Any]:
    root = ET.parse(path).getroot()  # noqa: S314 - our own pytest output
    suites = [root] if root.tag == "testsuite" else list(root)
    total = sum(int(s.get("tests", 0)) for s in suites)
    failures = sum(int(s.get("failures", 0)) for s in suites)
    errors = sum(int(s.get("errors", 0)) for s in suites)
    skipped = sum(int(s.get("skipped", 0)) for s in suites)
    failed_cases = []
    for case in root.iter("testcase"):
        for kind in ("failure", "error"):
            node = case.find(kind)
            if node is not None:
                failed_cases.append(
                    {
                        "test": f"{case.get('classname')}::{case.get('name')}",
                        "kind": kind,
                        "message": (node.get("message") or "")[:300],
                        "detail": (node.text or "")[-1200:],
                    }
                )
    return {
        "total": total,
        "passed": total - failures - errors - skipped,
        "failed": failures,
        "errors": errors,
        "skipped": skipped,
        "failures": failed_cases[:20],
    }


async def test(
    workspace: Workspace,
    runner: Runner,
    project: Project,
    *,
    path: str | None,
    keyword: str | None,
    coverage: bool,
) -> dict[str, Any]:
    require_scaffold(project)
    require_runtime(workspace, project)
    reports = workspace.project_path(project.slug, ".sdlc/reports")
    reports.mkdir(parents=True, exist_ok=True)
    junit = reports / "backend-junit.xml"
    junit.unlink(missing_ok=True)
    if path:
        workspace.project_path(project.slug, f"{BACKEND}/{path}")  # validates the path
    cmd = pack(project).test_command(
        junit=junit, coverage_dir=reports if coverage else None, keyword=keyword, path=path
    )
    res = await run_command(workspace, runner, project, cmd, timeout=1800)
    out: dict[str, Any] = {
        "ok": res.ok,
        "exit_code": res.exit_code,
        "run_id": res.run_id,
        "duration_seconds": round(res.duration_seconds, 1),
    }
    if junit.is_file():
        out["results"] = parse_junit(junit)
        out["junit_report"] = workspace.relative(junit)
    else:
        out["output_tail"] = (res.stdout + res.stderr).strip().splitlines()[-30:]
    if coverage:
        out["coverage_percent"] = pack(project).coverage_percent(res.stdout, reports)
    return out


def run(workspace: Workspace, procs: ProcessManager, project: Project, *, port: int) -> dict[str, Any]:
    require_scaffold(project)
    runtime = require_runtime(workspace, project)
    if not 1024 <= port <= 65535:
        raise SDLCError("port must be between 1024 and 65535")
    url = f"http://127.0.0.1:{port}"
    proc = procs.start(
        f"{project.slug}:backend",
        [runtime, *pack(project).run_args(port)],
        cwd=backend_dir(workspace, project),
        url=url,
    )
    healthy = procs.wait_http(proc, f"{url}/healthz", timeout=40)
    info = proc.info()
    info["healthy"] = healthy
    info["docs"] = f"{url}/docs"
    if not healthy:
        info["log_tail"] = procs.tail(proc.id, 40)
    return info


async def openapi_check(s: Session, workspace: Workspace, runner: Runner, project: Project) -> dict[str, Any]:
    """Export the live OpenAPI document from the generated app and compare it with the design."""
    require_scaffold(project)
    bp = pack(project)
    script = workspace.project_path(project.slug, f".sdlc/scripts/export_openapi{bp.script_suffix}")
    workspace.write_text(script, bp.openapi_export_script)
    out_file = workspace.project_path(project.slug, "docs/api/openapi.live.json")
    out_file.parent.mkdir(parents=True, exist_ok=True)
    cmd = Command(bp.script_args(str(script), str(out_file)), {"ENVIRONMENT": "test"})
    res = await run_command(workspace, runner, project, cmd, timeout=120)
    if not res.ok:
        return {"ok": False, "error": "could not import the app", **_brief(res)}
    live = json.loads(out_file.read_text(encoding="utf-8"))
    design = api.build_openapi(s, project)
    return {"ok": True, "live_spec": workspace.relative(out_file), **compare_specs(design, live)}


def _ops(spec: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    return {
        (m.upper(), p): op
        for p, item in spec.get("paths", {}).items()
        for m, op in item.items()
        if m in ("get", "post", "put", "patch", "delete")
    }


def _refname(schema: Any) -> str | None:
    if isinstance(schema, dict) and "$ref" in schema:
        return str(schema["$ref"]).rsplit("/", 1)[-1]
    return None


def compare_specs(design: dict[str, Any], live: dict[str, Any]) -> dict[str, Any]:
    d_ops, l_ops = _ops(design), _ops(live)
    missing = sorted(f"{m} {p}" for m, p in d_ops.keys() - l_ops.keys())
    extra = sorted(f"{m} {p}" for m, p in l_ops.keys() - d_ops.keys())
    mismatches = []
    for key in sorted(d_ops.keys() & l_ops.keys()):
        d, live_op = d_ops[key], l_ops[key]
        route = f"{key[0]} {key[1]}"
        if d.get("operationId") != live_op.get("operationId"):
            mismatches.append(f"{route}: operationId {d.get('operationId')} != {live_op.get('operationId')}")
        d_body = _refname(
            d.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema")
        )
        l_body = _refname(
            live_op.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema")
        )
        if d_body and d_body != l_body:
            mismatches.append(f"{route}: request body {d_body} != {l_body}")
        d_ok = next((c for c in d.get("responses", {}) if c.startswith("2")), None)
        l_ok = next((c for c in live_op.get("responses", {}) if c.startswith("2")), None)
        if d_ok != l_ok:
            mismatches.append(f"{route}: success status {d_ok} != {l_ok}")
        elif d_ok:
            d_resp = _refname(
                d["responses"][d_ok].get("content", {}).get("application/json", {}).get("schema")
            )
            l_resp = _refname(
                live_op["responses"][l_ok].get("content", {}).get("application/json", {}).get("schema")
            )
            if d_resp and d_resp != l_resp:
                mismatches.append(f"{route}: response {d_resp} != {l_resp}")
    schema_diffs = []
    d_schemas = design.get("components", {}).get("schemas", {})
    l_schemas = live.get("components", {}).get("schemas", {})
    for name, schema in sorted(d_schemas.items()):
        if name in ("Error", "ValidationError"):
            continue
        ls = l_schemas.get(name)
        if ls is None:
            if any(name in json.dumps(op) for op in d_ops.values()):
                schema_diffs.append(f"{name}: missing in the app")
            continue
        d_props, l_props = set(schema.get("properties", {})), set(ls.get("properties", {}))
        if d_props != l_props:
            schema_diffs.append(
                f"{name}: design-only {sorted(d_props - l_props)}, app-only {sorted(l_props - d_props)}"
            )
    in_sync = not (missing or extra or mismatches or schema_diffs)
    return {
        "in_sync": in_sync,
        "designed_not_implemented": missing,
        "implemented_not_designed": extra,
        "operation_mismatches": mismatches,
        "schema_differences": schema_diffs,
    }
