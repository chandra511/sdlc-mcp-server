# Stack packs

A **stack pack** is the part of SDLC Forge that knows one framework. A **stack preset** picks the packs for a
project. The design (data model, API design, auth and roles), the gates and the delivery tooling are the same
whatever the stack. The pack turns the design into code and tells the other tools how to run, migrate,
package and review that code.

This page covers the backend and frontend packs that ship today, the interfaces they implement and how to
write a new one. It is the guide for extension authors.

## Presets

| Preset | Backend pack | Frontend |
|---|---|---|
| `fastapi-react-postgres` (default) | `fastapi`: FastAPI, SQLAlchemy 2.0, Alembic | React + Vite + TypeScript |
| `fastapi-postgres-api` | `fastapi` | none |
| `django-react-postgres` | `django`: Django 5.2, Django REST framework, Django migrations | React + Vite + TypeScript |
| `django-postgres-api` | `django` | none |
| `fastapi-nextjs-postgres` | `fastapi` | `nextjs`: Next.js 16 (App Router) + TypeScript |
| `django-nextjs-postgres` | `django` | `nextjs` |

`project_create(stack_preset=...)` stores the preset in `project.stack`. The backend pack is
`project.stack["backend"]["framework"]`. Projects created before packs existed have no framework and use
`fastapi`. `stack_presets_list` shows every preset.

## The two backend packs side by side

Both packs generate the **same HTTP contract** from the same design. The same React frontend, smoke test,
OpenAPI drift check and acceptance stubs work with either one.

| | `fastapi` | `django` |
|---|---|---|
| Models | SQLAlchemy 2.0 declarative (`app/models/`) | Django models (`app/models/`), same table and index names |
| Validation | Pydantic schemas `{Entity}Create/Update/Read/List` | DRF serializers `{Entity}CreateSerializer`…, components named `{Entity}Create`… |
| Routes | `APIRouter` with designed paths and operation ids | `Router` decorators (`app/api/routing.py`) over generated DRF `APIView`s, one per path |
| Live OpenAPI | FastAPI's `/openapi.json` | drf-spectacular at `/openapi.json` (designed operations only) |
| Migrations | Alembic, `backend/migrations/versions/` | `manage.py makemigrations/migrate`, `backend/app/migrations/` |
| Migration review | Alembic `op.*` rules | `migrations.*` operation rules (`review_django_source`) |
| Dev server | `uvicorn app.main:app` | `manage.py runserver` |
| Container | gunicorn + uvicorn workers, non-root, read-only root fs | gunicorn (gthread) with `app.wsgi`, non-root, read-only root fs |
| Tests | pytest + TestClient, SQLite in memory or `TEST_DATABASE_URL` | pytest-django + a JSON client with the same call shape |

Common to both:

- **Errors** are `{"detail": ...}`. Validation errors are 422 with a `detail` list of `{loc, msg, type}`. A
  missing or bad token is 401 with `WWW-Authenticate: Bearer`, a missing role is 403, a unique or foreign-key
  conflict is 409, and an unknown route is a JSON 404. Responses never include stack traces.
- **Lists** return `{items, total, limit, offset}` and accept `limit`, `offset` and `sort` (`-field` for
  descending).
- **Auth** (`backend_add_auth`): argon2id passwords, HS256 JWT access and refresh tokens, login lockout,
  registration with the default role only. The endpoints are `/api/v1/auth/register|login|refresh|me`.
- **Operations**: `/healthz`, `/readyz` (checks the database), `/metrics` (Prometheus RED metrics), JSON logs
  with request ids, and security headers (HSTS outside dev).
- **Configuration** uses the same environment variables: `ENVIRONMENT`, `DATABASE_URL` (SQLAlchemy-style
  URLs, including `postgresql+psycopg://`), `SECRET_KEY`, `CORS_ORIGINS` (JSON list), `LOG_LEVEL`. The
  Django pack also reads `ALLOWED_HOSTS`. Port 8000.
- **Regeneration**: generated files are owned by SDLC Forge and recorded in a hash manifest, so a
  hand-edited file is reported as a conflict, not overwritten. Services (`app/services/<entity>.py`) and
  custom endpoints (`app/api/v1/custom.py`, 501 stubs) are yours. Only their import region is refreshed,
  and new stubs are appended.

### Notes on the Django pack

- There is no `django.contrib.auth`. Users are the designed `User` entity, and authentication is a DRF
  authentication class that reads the bearer token. Admin, sessions and CSRF are not installed: the API is
  token-only.
- `app/migrations/` is not scaffolded. Until the first `db_migration_create`, the test database is built
  from the models. After that, `tests/test_migrations.py` checks that the migrations match the models
  (`makemigrations --check`) and that each one renders to SQL.
- Migration names come from the message (`0002_drop_order_note`). `db_downgrade` accepts `base` (becomes
  `zero`), `-N`, or a migration name.
- Path parameters are validated like bodies. A bad int or UUID returns 422 with `loc: ["path", name]`.

## How a pack plugs in

```
services/packs/
  base.py      BackendPack (ABC), Command, Design, GovernanceMarker
  fastapi.py   FastApiPack
  django.py    DjangoPack
  __init__.py  BACKEND_PACKS registry, backend_pack(project)
templates/backend-<name>/   Jinja templates for the pack's static files
services/codegen_<name>.py  builders for the design-driven files (optional, by convention)
```

Shared code calls the pack and never branches on the framework:

| Caller | Uses |
|---|---|
| `services/backend.py` (scaffold, generate, run, openapi check) | `context`, `static_files`, `design_files`, `write_custom`, `ownership_rules`, `generate_note`, `run_args`, `openapi_export_script` |
| `services/dbtools.py` (db_* tools) | `migrations_dir`, `migration_files`, `revision_of`, `review_file`, `mig_*`, `parse_status`, `pending`, `no_changes`, `query_script` |
| `services/containers.py`, `services/k8s.py` | `container_migrate` (compose `migrate` service, Helm hook Job) |
| `services/cicd.py` | `ci_migrate` (GitHub Actions and GitLab CI) |
| `services/ops.py` | `schema_version_sql` (restore drill) |
| `services/governance.py` | `governance` markers (compliance evidence) |
| `services/gate_evidence.py` | `migration_files`, `review_file` (migrations-reviewed gate) |
| `services/testing.py` | `acceptance_imports`, `acceptance_fixtures` |
| `services/frontend.py` | `e2e_commands` (Playwright's backend starter) |

### The interface

Class attributes:

| Attribute | Meaning |
|---|---|
| `framework` | Key used in presets and `project.stack["backend"]["framework"]` |
| `title`, `template_dir` | Display name; template folder under `src/sdlc_forge/templates/` |
| `migrations_rel` | Folder of migration scripts, relative to `backend/` |
| `container_migrate` | Command the image runs to migrate (compose and Kubernetes) |
| `ci_migrate` | Shell step that migrates `$TEST_DATABASE_URL` in CI |
| `schema_version_sql` | SQL that prints the schema version of a restored database |
| `openapi_export_script` | Python run in the venv; writes the live OpenAPI JSON to `argv[1]` |
| `query_script` | Read-only SQL runner for `db_query` (`argv`: url, sql, limit; prints JSON) |
| `acceptance_imports`, `acceptance_fixtures` | Header and fixture signature for acceptance-test stubs |
| `governance` | `{control: GovernanceMarker(path, needle)}` for `authentication`, `lockout`, `refresh`, `passwords`, `headers`, `validation`, `errors`, `logging` |

Methods:

| Method | Returns |
|---|---|
| `context(project, entities, default_db_url=)` | Template context for static files |
| `static_files(ctx)` | `GenFile`s that do not depend on entities |
| `design_files(design)` | `GenFile`s generated from the design (mode `"once"` for user-owned files) |
| `ownership_rules(design)` | Optional: entity -> (owner column, bypass roles) for packs that generate per-record ownership checks (FastAPI does; default none). A file in `design_files` replaces a `static_files` file with the same path |
| `write_custom(workspace, project, custom, entities, dry_run=)` | Creates or extends the custom-endpoint module; `{"stubs_added": [...]}` |
| `run_args(port)` | venv-python arguments for the dev server |
| `e2e_commands()` | `{"migrate": [...], "serve": [... "{port}" ...]}` for the Playwright starter |
| `mig_create(url, message, autogenerate)` | `Command` that writes a new migration |
| `mig_prepare_autogenerate(url)` | Optional `Command` run before autogenerate (Alembic upgrades first) |
| `mig_upgrade(url, target)`, `mig_downgrade(url, target, backend, current)` | `Command`s; `target` is `head`, `base`, `-N` or a revision |
| `mig_status(url)` + `parse_status(outputs)` | Status commands and their parsed `(current, heads)` |
| `pending(backend, current)` | Migration files not yet applied |
| `no_changes(output)` | True when autogenerate found nothing to do |
| `revision_of(path)`, `review_file(path)` | Revision id of a file; static safety review (`safe`, `destructive`, `findings`) |
| `describe()` | Summary for tool output |

A `Command` is `python <args>` run with the backend's virtualenv in `backend/`, plus extra environment
variables. It goes through the Runner, so it keeps the allowlist, timeouts, output redaction and audit log.

## Writing a new backend pack

1. **Templates.** Add `src/sdlc_forge/templates/backend-<name>/`. Use `.j2` files for anything that needs
   the context. Include the Dockerfile (non-root, read-only root filesystem, a `HEALTHCHECK` on `/healthz`),
   a `pyproject.toml` with the dev tools the quality gates run (`ruff`, `mypy`, `bandit`, `pip-audit`,
   `pytest`, `pytest-cov`), `.env.example` and the test fixtures.
2. **Design builders.** Generate models, validation and routes from `Design`. Reuse
   `codegen_python.classify`, `module_name`, `assoc_table`, `ident` and the `TestFlavor` CRUD test bodies
   (`build_entity_tests(..., flavor=...)`) so names and tests match the other packs.
3. **Pack class.** Subclass `BackendPack`, fill in every attribute and method, then register an instance in
   `BACKEND_PACKS` in `services/packs/__init__.py`.
4. **Preset.** Add one or more entries to `STACK_PRESETS` in `services/projects.py`, with
   `"backend": {"framework": "<name>", ...}`.
5. **Keep the contract.** Use the designed paths, operation ids and component names, the error shapes, the
   list envelope, the environment variables and port 8000, plus `/healthz`, `/readyz` and `/metrics`.
   `backend_openapi_check` must report `in_sync`, and `smoke_test` must pass. Route decorators must
   start with `@<router>.<method>("<path>"` (either quote style) so `api_validate` can find drift without
   importing the app.
6. **Tests.** Add a fast generation test and slow end-to-end tests, as `tests/integration/test_stack_django.py`
   does: install, migrate, run the generated suite (coverage at least 80%), OpenAPI in sync, lint, type check
   and SAST clean, and a destructive migration gated. Then deploy with compose and run the smoke test. Add
   unit tests for migration commands and the review rules (`tests/unit/test_stack_packs.py`).

## Frontend packs

The frontend pack is `project.stack["frontend"]["framework"]` (`react` or `nextjs`; `frontend_scaffold` records
`react-vite` or `nextjs`, which resolve to the same packs). API-only presets and older projects use `react`.

| | `react` | `nextjs` |
|---|---|---|
| Framework | React 18, Vite, React Router | Next.js 16 App Router, React 19 |
| Routes | `src/App.tsx` route table | file system: `src/app/[entity]/page.tsx`, `new/`, `[id]/`, `[id]/edit/` |
| Custom pages | `src/pages/custom/<Name>Page.tsx` + `src/customRoutes.tsx` | `src/app/<route>/page.tsx` |
| API in dev | Vite proxy | route handlers `src/app/api/[...path]`, `healthz`, `readyz` |
| API in production | nginx `proxy_pass http://backend:8000` | the same route handlers; `BACKEND_URL` read at request time |
| Security headers | `nginx.conf` | `src/proxy.ts` + `src/security.ts`, CSP with a per-request nonce |
| Production image | nginx-unprivileged (uid 101), port 8080 | `node server.js` from standalone output (uid 1000), port 8080 |
| Writable paths | `/tmp` | `/tmp`, `/app/.next/cache` |
| Build output | `dist/` | `.next/` |
| Playwright | Vite dev server | `next build` + the standalone server (`E2E_DEV=1` for `next dev`) |

Shared by both, from `templates/frontend-common/`: the entity metadata types and form helpers (`meta.ts`),
the auth context, the field inputs (including many-to-many pickers), tokens in `sessionStorage`, the styles,
the API client tests, the Playwright spec and the backend starter. The design-driven files
(`src/api/types.ts`, `endpoints.ts`, `auth.ts`, `src/entities.meta.json`, `src/entities.ts`,
`src/app.config.json`) are the same for every pack. Both packs ship ESLint (typescript-eslint, React hooks),
`tsc --noEmit`, Vitest + Testing Library and the same npm scripts (`lint`, `typecheck`, `test`, `build`), so
`quality_lint`, `quality_typecheck`, `frontend_test` and the CI steps need nothing per framework.

The Next.js app renders in the browser (tokens live in `sessionStorage`), so the server sends a loading state
and every page is dynamic: that is what lets each response carry a fresh CSP nonce. The policy matches the
React pack's nginx one except `script-src 'self' 'nonce-…' 'strict-dynamic'` and the nonce in `style-src`;
`next dev` relaxes it (`'unsafe-eval'`, inline styles, websockets).

### How a frontend pack plugs in

```
services/packs/
  frontend_base.py  FrontendPack (ABC), FrontendDesign, js_args
  react_vite.py     ReactVitePack
  nextjs.py         NextJsPack
  __init__.py       FRONTEND_PACKS registry, frontend_pack(project)
templates/frontend-common/   framework-neutral files every pack starts from
templates/frontend-<name>/   the pack's own files (a file with the same path replaces the common one)
```

| Caller | Uses |
|---|---|
| `services/frontend.py` (scaffold, generate, add page, build, run) | `context`, `static_files`, `design_files`, `scaffold_name`, `add_page`, `build_dir`, `dev_command`, `describe` |
| `services/containers.py` (compose, Helm) | `container_port`, `container_env`, `container_writable`, `container_resources`, `probe_paths` |
| `services/k8s.py` | `container_port`, `container_uid`, `container_env`, `container_writable`, `probe_paths` |
| `services/cicd.py` | `ci_steps` (GitHub Actions and GitLab CI) |
| `services/dast.py` | `container_port` (ZAP baseline target) |

Class attributes: `framework`, `scaffold_name`, `title`, `template_dirs`, `once` (files written once, then
yours), `dev_port`, `build_dir`, `container_port` (8080), `container_uid`, `container_writable`,
`probe_paths`, `container_resources`, `ci_steps`, `e2e_alerts` (the Playwright locator for error alerts; Next.js
filters out its empty route announcer). Methods: `container_env(backend_url)`, `dev_command(port)`,
`context(project, e2e)`, `static_files(ctx)`, `design_files(design)` (the default writes the shared typed
client and metadata), `add_page(...)` and `describe()`.

### Writing a new frontend pack

1. Add `templates/frontend-<name>/` with the framework's config, entry points and routes. Reuse the files in
   `frontend-common/` (import `meta.ts`, `auth/AuthContext.tsx`, `components/FieldInput.tsx`); override one by
   shipping the same path. Provide the npm scripts `dev`, `build`, `typecheck`, `lint`, `test` and `e2e`.
2. Serve the API on the same origin (`/api`, `/healthz`, `/readyz` go to the backend) and send the same
   security headers as `frontend-react-vite/nginx.conf`.
3. Ship a Dockerfile that listens on 8080 as a non-root user with a `HEALTHCHECK`, and works with a
   read-only root filesystem (list the writable paths in `container_writable`).
4. Subclass `FrontendPack`, register it in `FRONTEND_PACKS`, and add presets in `services/projects.py`.
5. Tests: a fast generation test and slow ones (install, lint, unit tests, build, Playwright against the
   live backend, compose deploy with the smoke test), as `tests/integration/test_stack_nextjs.py` does.
