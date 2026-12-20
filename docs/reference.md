# SDLC Forge reference

The detailed reference for every part of the server, by area: what each toolset does, what the gates check,
what the generated applications contain and how each piece was verified. For an overview and setup, start
with the [README](../README.md); for one line per tool, see [tools.md](tools.md).

Contents:

- [Server foundation](#server-foundation)
- [Projects, lifecycle, requirements and planning](#projects-lifecycle-requirements-and-planning)
- [Design: architecture, data model, API, UX](#design-architecture-data-model-api-ux)
- [Backend and database](#backend-and-database)
- [Frontend](#frontend)
- [Quality, testing and security](#quality-testing-and-security)
- [Version control, CI/CD and containers](#version-control-cicd-and-containers)
- [Environments, deployment and release](#environments-deployment-and-release)
- [Operations, documentation, handover and governance](#operations-documentation-handover-and-governance)
- [Deploy providers, integrations and stack packs](#deploy-providers-integrations-and-stack-packs)

## Server foundation

| Piece | Where | What it does |
|---|---|---|
| MCP server | `src/sdlc_forge/app.py` | Runs on MCP SDK 2.x `MCPServer` over stdio or Streamable HTTP (with bearer token) |
| Config | `config.py`, `sdlc-forge.toml` | TOML file + `SDLC_*` env vars, policy / runner / provider sections |
| Workspace jail | `core/workspace.py` | All paths stay under `workspace_root`. Blocks `..`, absolute paths, drive letters, ADS and symlink escapes. Atomic writes with diff preview |
| Runner | `core/runner.py` | Allowlisted executables, no shell, deny/confirm rules per subcommand, env scrubbing, timeouts that kill the whole process tree, capped and redacted output, saved logs |
| State DB | `db/` | SQLAlchemy 2.0 + Alembic. Migrations apply on startup |
| Audit log | `core/audit.py` | Middleware records every tool call with redacted arguments |
| Confirmations | `core/confirm.py` | Single-use, short-lived tokens bound to the exact action and arguments |
| Toolsets | `core/toolsets.py` | Turns tool groups on and off at runtime and sends `tools/list_changed` |
| Redaction | `core/redact.py` | Removes tokens, keys, passwords, DSN credentials and registered secret values |

### Tools (`core` toolset)
`server_info`, `doctor`, `toolsets_list`, `toolsets_enable`, `toolsets_disable`, `audit_query`,
`run_log`, `logs_prune` (needs confirmation).

## Projects, lifecycle, requirements and planning

Projects move through phases: `inception -> requirements -> design -> implementation -> testing ->
staging -> release -> maintenance`. Each step forward is checked by a **phase gate**. A failed gate leaves
the project where it is, and every decision is recorded. Overriding a gate or moving back a phase needs a
written reason.

| Toolset | Tools |
|---|---|
| `project` | `project_create` (folder, `sdlc.yaml`, README, CHANGELOG, `.gitignore`, `git init`, dev/staging/prod environments), `project_list`, `project_get`, `project_update`, `project_archive`, `project_status` (dashboard), `lifecycle_gates`, `lifecycle_advance`, `stack_presets_list` |
| `requirements` | `stakeholder_add/list/remove` (with RACI), `requirement_add/update/get/list`, `requirements_approve`, `requirement_validate` (finds ambiguous words, untestable NFRs, missing acceptance criteria, duplicates, missing NFR categories), `requirements_export` (PRD / SRS / CSV into `docs/`, with diff preview), `traceability_matrix` |
| `planning` | `epic_create/list`, `story_create/update/get/list` (Gherkin criteria, Fibonacci points, Definition of Ready and Done checks), `estimate_assist`, `task_create/update/list` (board), `sprint_create/plan/start/close/list` (capacity checks, velocity, carry-over), `risk_add/update/list`, `roadmap_generate` (Mermaid gantt + forecast) |

Every gate is checked automatically against recorded evidence: **inception -> requirements** (vision,
stakeholders, a decision-maker, one Accountable), **requirements -> design** (functional requirements,
acceptance criteria and approval on every MUST, NFRs for performance/security/availability, validation clean),
**design -> implementation** (see Design), and the later gates described in their sections below. A failing
rule says what is missing; only the user can override a gate, with a recorded reason.

### Phase order

A tool that changes a project runs only once the project has reached the tool's phase
(`services/phase_guard.py`). The rule is checked in a server middleware before the tool runs, and a
refused call is recorded in the audit log.

A refusal tells the agent what to do instead, in its text and as structured content:
- **The reason:** the tool's phase and the project's phase.
- **`next_gate.failing_checks`:** each rule of the project's next gate that still fails, with its
  description and the tool that fixes it (the same hints as `flow_status`).
- **`runnable_now_in_toolset`:** the tools from the refused tool's toolset that can run in the current
  phase.

| Earliest phase | Tools that change a project |
|---|---|
| inception | `project`, `requirements`, `planning`, `vcs`, `docs`, `governance`, `tracker` |
| design | `architecture`, `ux`; threat model and ASVS checklist; SLOs; test plans, test cases and acceptance scenarios |
| implementation | `backend`, `frontend`, `database`, `quality`, `cicd`, `containers`, `environments`, `security` scans, `testing` runs and defects; local monitoring; licence report; `version_bump` |
| staging | `deploy`, `release`, `ops`, `handover`; UAT checklist; environment database backup and restore |
| release | `release_publish`, `release_yank`, hotfixes, and any deploy, promote, rollback or env up/down on a protected environment (`prod` by default) |

- **Not limited:** read-only tools, and tools without a `project` argument (`project_create`, `doctor`,
  toolset switches).
- **Going back:** allowed. A later phase can still use an earlier phase's tools.
- **What can run now:** `phase_tools` lists the tools available in the project's phase, by toolset, and
  the phase in which each other one unlocks.
- **Turning it off:** `policy_set require_phase_order false` turns the rule off for one project. That
  relaxes a control, so it needs confirmation and a reason. The server setting
  `policy.enforce_phase_order = false` turns it off everywhere.

### Tool list by phase

With `toolsets_follow_phase` on (the default), the server lists the tools for the phase of the project
the agent last worked on, and tells the client (`tools/list_changed`) when that changes: after a call
on another project, or after `lifecycle_advance`. Each phase has **work** toolsets and **reference**
toolsets (`PHASE_TOOLSETS` in `services/phase_guard.py`):
- **Work toolsets:** every tool that can run in the phase is listed.
- **Reference toolsets:** only the read-only tools are listed. During implementation, for example, the
  agent reads the design but does not edit it.

| Phase | Tools listed | Work toolsets | Reference |
|---|---|---|---|
| inception, requirements | 60 | project, requirements, planning, docs | |
| design | 107 | project, requirements, planning, architecture, ux, security, testing, docs | |
| implementation | 139 | project, planning, backend, frontend, database, quality, testing, vcs, docs | architecture, ux, security |
| testing | 147 | project, planning, backend, frontend, database, quality, testing, security, vcs, docs | architecture |
| staging | 153 | project, testing, security, vcs, cicd, containers, environments, deploy, release, ops, handover, docs | planning, database |
| release | 107 | project, environments, deploy, release, ops, handover, docs, governance | testing, security, vcs |
| maintenance | 182 | project, backend, frontend, database, testing, vcs, environments, deploy, release, ops, docs | planning, quality, security, architecture |

- **Always listed:** the `core` toolset.
- **Loaded by hand:** toolsets the agent loads itself with `toolsets_enable` stay listed across switches
  until it disables them.
- **Unlisted tools:** calling a tool that isn't listed returns how to load it, instead of an unknown-tool
  error.
- **One shared server:** over HTTP, all clients of one server share one tool list.
- **Turning it off:** `toolsets_follow_phase = false` lists the fixed `toolsets` set instead.

## Design: architecture, data model, API, UX

| Toolset | Tools |
|---|---|
| `architecture` | `adr_create/update/supersede/list` (MADR files in `docs/adr/` plus an index), `component_add/remove/list` (C4: people, external systems, frontend, services, databases...), `architecture_diagram` (Mermaid context and container views), `data_model_define/list/validate/diagram`, `data_entity_remove` (entities, typed fields, relations, indexes; Mermaid ER diagram), `api_design`, `api_crud_design`, `api_endpoint_remove`, `api_list`, `api_spec_export` (OpenAPI 3.1 at `docs/api/openapi.yaml`, schemas derived from the data model), `api_validate` (API lint, plus drift against FastAPI routes in `backend/`), `nfr_checklist`, `nfr_address`, `design_review`, `architecture_document` |
| `security` | `threat_model_generate` (STRIDE threats derived from components, relations, endpoints and data fields), `threat_add/update/list` |

The **design -> implementation** gate checks: an accepted ADR; system components that each have a
technology; a data model with no validation errors; an API design with no lint errors; a threat model with
no open threat scoring 12 or more; design measures recorded for every MUST NFR; and a planned sprint for
Scrum projects.

### Business rules in the data model

The data model carries the application's rules, not just its columns. `data_model_define` accepts them per
field and per entity, `data_model_validate` checks them, and every backend pack enforces them in the generated
app (one small rule engine per language, fed by the same compiled rule data), with API tests for each rule.
The frontend gets the same rules: forms check them before sending, and detail pages show workflow actions.

| Rule | Where | Effect in the generated app |
|---|---|---|
| `min` / `max`, `min_length`, `pattern` (+ `example`) | field | 422 with a field message; form inputs get the same limits |
| `date_rule`: `future`, `today_or_future`, `past`, `today_or_past` | date/datetime field | 422; the date picker blocks other days |
| `access`: `create_only`, `read_only` | field | left out of update (or all) request bodies; 422 if sent |
| `write_roles` | field | 403 for other roles; the form hides the field from them |
| `workflow` (`field`, `initial`, `transitions` with `from`, `to`, `roles`, `label`) | entity | the state is server-set; `api_crud_design` adds `POST <item>/transitions/<name>` per action (403 wrong role, 409 wrong state); buttons on the detail page |
| `computed` (`field`, `expression` over number fields and `relation.field`, `+ - * /`) | entity | recalculated on every write; clients cannot set it |
| `checks` (`relation`, `field`, `equals`, `message`, `on`) | entity | 422 when the referenced record does not match, e.g. "product must be available" |

Example (a bakery order): quantity 1-50, pickup date in the future, `total = quantity * product.price`, the
product must be available, staff move an order new -> baking -> ready, a customer may only cancel a new one.

### Delivery flow (team stages, sign-offs, status board)

`flow_start` runs a project team by team, like a software company: analysis, architecture, UX, backend,
frontend, QA, DevOps and release. Each stage has an owner, an approver role (product owner, tech lead,
design lead, QA lead, DevOps lead) and exit checks built from the evidence the other tools record (the gate
rules plus stories written per requirement, recorded backend and frontend test runs and the accessibility
audit). `flow_signoff` records a named person's sign-off of a stage whose checks pass, after the user
confirms it (confirm token). Once the flow is started, every lifecycle gate also needs the sign-off of the
stages working in that phase (`stages-signed-off`). `flow_status` is the status board: per stage the owner,
checks, state (`in_progress`, `ready_for_signoff`, `signed_off`, `reopened` when a check fails after
sign-off), what blocks the phase and the next actions, written to `docs/delivery/status.md`. The
`deliver_project` prompt walks an agent through the whole flow.

### From requirements to design (design proposals and story traceability)

The agent turns the requirements and stories into one design proposal (`design_proposal_format` gives the
format and an example): entities with their rules, CRUD and custom endpoints, personas, screens, journeys and
the theme, where every endpoint and screen names the stories it serves. `design_apply` checks the whole
proposal at once (data model validation, API lint, UX review, unknown story keys, and coverage: every MUST
story needs an endpoint, and a screen when there is a frontend). Nothing is stored while there are errors;
`dry_run=false` stores it and writes `docs/api/openapi.yaml` and `docs/ux`.

`traceability_stories` lists, per story, the endpoints, screens and tests that serve it (a test counts when a
test file names the story key and is not only skipped stubs) and writes `docs/traceability-stories.md`. The
design gate has a `stories-designed` rule built on it.

### Acceptance tests from acceptance criteria

Each Given/When/Then criterion of a story becomes one or more executable scenarios (`acceptance_define`,
`testing` toolset): API steps (`as` a role, `request` "POST /api/v1/orders" with a `body`, expected `status`
and `json` subset, `save` values for later steps) or UI steps (`open`, `fill` by label, `click`, `see`,
`url`), with variables like `{tomorrow}` and saved ids. The server checks every request against the API
design, the roles and the variables, and warns about criteria of MUST stories without a scenario.
`acceptance_run` generates `frontend/e2e/acceptance/<story>.spec.ts` and runs it with Playwright against a
fresh, seeded backend (signing in with the per-role demo accounts), and records the result per story and
criterion. The release gate (`staging -> release`) has an `acceptance-passed` rule: every criterion of every
MUST story has a scenario and all pass in the latest run. `acceptance_list` shows the scenarios, the review
and that status.

### User experience (`ux` toolset)

The UX team's work is data too, designed after the data model and API and checked against them.

| Tool | What it does |
|---|---|
| `ux_personas_define` | personas: the app role each signs in with (or `visitor`), goals, frustrations, devices |
| `ux_screens_define` | screens per task: `list`, `catalogue`, `board`, `calendar`, `dashboard`, `form`, `wizard`, with roles, fields, steps, widgets, a card action and the stories they serve |
| `ux_journeys_define` | each persona's path through the screens |
| `ux_design_system_set` | brand and accent colour, font, radius, density, light/dark mode; colours are adjusted until text meets WCAG AA on every background |
| `ux_review` | errors when a role cannot use a screen (by the API's roles), a form misses a required field or sets a server-set one, a board has no status field, a journey uses a screen its persona may not open; warnings for MUST stories without a screen |
| `ux_document` | `docs/ux/README.md` (personas, Mermaid journeys, screens, contrast table) and `docs/ux/wireframes.html` with sample data |
| `ux_audit` | opens every screen in Chromium as a user of a role allowed to see it (the seed adds a `<role>@example.com` demo account per role), runs axe-core (WCAG 2.1 A/AA) and saves `docs/ux/screenshots/<screen>.png`; serious or critical findings fail |
| `ux_get`, `ux_remove` | read or remove parts of the design |

The frontend packs turn the design into the app: `src/screens.meta.json` and `src/theme.css` are generated,
every screen gets its route and view, the navigation and each role's home page follow the design, a catalogue
card's action opens the create form prefilled, and a test renders every screen. Seed data reads like the
business (`examples` on a field, or realistic values chosen by field name). The design gate
(design -> implementation) requires personas, screens and a review without errors when the project has a
frontend.

## Backend and database

The backend is **generated from the design records**: the data model and the API design. Routes therefore
use the exact designed paths and operation ids, and `backend_openapi_check` proves the running app matches
the contract.

| Toolset | Tools |
|---|---|
| `backend` | `backend_scaffold`, `backend_generate`, `backend_add_resource`, `backend_add_auth`, `backend_add_background_jobs`, `backend_add_cache`, `backend_add_email`, `backend_add_file_storage`, `backend_install`, `backend_test`, `backend_run`, `backend_stop`, `backend_processes`, `backend_logs`, `backend_openapi_check` |
| `database` | `db_migration_create` (Alembic autogenerate and safety review), `db_migration_review`, `db_migration_status`, `db_migrate`, `db_downgrade`, `db_seed`, `db_query` (read-only), `db_schema_diff` (drift between environments), `db_index_advisor`, `db_backup`, `db_backup_list`, `db_restore` |

**Generated backend** (`<project>/backend/`):
- **Stack:** FastAPI, SQLAlchemy 2.0 (sync sessions) and Alembic, with PostgreSQL or SQLite. Settings come
  from env / `.env`.
- **Request handling:** JSON logs with request ids, security headers, and error responses without stack
  traces. Integrity errors return 409, validation errors 422, and missing records 404.
- **Layers:** models, then schemas (`Create`, `Update`, `Read`, `List`), a generic repository, and services.
  Per-entity services (`app/services/<entity>.py`) are created once and are yours to edit.
- **API behaviour:**
  - List endpoints are paginated and sortable, with a page-size cap.
  - Foreign keys are checked before writes (422).
  - Soft delete, uuid or integer ids, enums, decimals and many-to-many tables are supported.
  - Many-to-many links are id lists in the API (`Tag.products` -> `product_ids`): create and update take
    the linked ids (unknown ids are a 422), and reads return them.
  - **Record ownership:** an entity with a many_to_one reference to `User` (e.g. `Order.customer`) is owned
    by that user. Signed-in users only list, read, change and delete their own records; anyone else's is a
    404, like a missing record. Creating or moving a record to another owner is a 403. `admin`, and roles the
    API design grants extra rights to, see everything. The rules are in `app/core/ownership.py`; a service
    can override `ownership()`. This is the mitigation for the threat model's IDOR threats.
- **Auth (`backend_add_auth`):**
  - Passwords are hashed with argon2id; tokens are JWT access and refresh tokens.
  - Logins lock after repeated failures. The counts are kept in memory by default; set `REDIS_URL` to keep
    them in Redis so every replica sees them.
  - Role checks run per endpoint.
  - Password hashes are never returned; clients send `password`, which the service hashes.
- **Custom endpoints:** anything outside the CRUD pattern becomes a 501 stub in `app/api/v1/custom.py`. Later
  generations only append new stubs.
- **Add-ons** (FastAPI, Django and Express; each brings its own tests and works without extra services in
  development and tests):

  | Tool | FastAPI | Django | Express | Without Redis / in dev |
  |---|---|---|---|---|
  | `backend_add_background_jobs` | ARQ | Celery | BullMQ | `enqueue` runs the task at once |
  | `backend_add_cache` | `app/core/cache.py` (Redis) | Django cache framework | `src/core/cache.ts` (ioredis) | in-memory cache |
  | `backend_add_email` | smtplib | Django mail | nodemailer | `console` backend logs instead of sending |
  | `backend_add_file_storage` | local folder or S3 (boto3) | `STORAGES` (django-storages for S3) | local folder or S3 (AWS SDK) | local folder |

  Tasks live in a tasks module that is yours (written once); the rest is regenerated. `compose_generate` then
  adds a `redis` service, a `worker` service running the pack's worker command, an `uploads` volume for local
  storage, and passes the add-on settings (`EMAIL_BACKEND`, `SMTP_*`, `STORAGE_BACKEND`, `S3_*`...) from the
  environment's config and secrets into the containers. Not covered yet: Kubernetes, the cloud providers and
  the blue-green/canary compose file get no Redis or worker; point `REDIS_URL` at a managed Redis and run the
  worker command as its own deployment there.
- **Tests:** pytest with factories and CRUD/auth/role tests for every designed endpoint, ownership tests
  (another user's records are hidden, privileged roles see them), many-to-many link tests, the Redis lockout
  (with fakeredis), plus a test that the migrations build exactly the models' schema. They run on in-memory SQLite, or on `TEST_DATABASE_URL`.
- **Also included:** seed data (`python -m app.seed`), a non-root multi-stage Dockerfile, and for PostgreSQL a
  `deploy/compose.dev.yaml` database.

**Safe regeneration:**
- Generated files are tracked by hash in `.sdlc/generated.json`.
- A file you edited is never overwritten. It is reported as a conflict, unless its `sdlc-forge` regions can
  be refreshed or you pass `force`.

**Migration safety:**
- Every new migration is reviewed. Dropped tables or columns, NOT NULL columns without a default, type
  changes, renames, raw SQL and missing downgrades are flagged.
- `db_migrate` needs confirmation for protected environments and for destructive migrations.
- SQLite databases are backed up before migrating, downgrading or restoring.

**Verified:** a generated sample (4 entities, auth, roles, soft delete, uuid, many-to-many) installs, migrates
and passes its own 49 tests with 95% coverage. Its live OpenAPI matches the design. Run that check with
`SDLC_SLOW_TESTS=1 pytest -k end_to_end` (about 1 minute, needs PyPI).

**Limits:**
- **PostgreSQL:** used by the staging and prod environments (deploys, migrations, `pg_dump` backup and
  restore). The generated test suite itself uses SQLite.
- **Ownership:** only one owner per record (a reference to `User`). Team or tenant ownership, and records
  shared with other users, are up to you (override `ownership()` in the service).
- **Many-to-many links:** the side that declares the relation reads and writes the ids (`product_ids`); the
  other side shows them read-only (`Product.tag_ids`, named by `back_populates`). That inverse list is left
  out when the linking records belong to users, because it would show other users' record ids.
- **Redis:** the generated compose file and Helm chart don't start Redis; point `REDIS_URL` at your own.

## Frontend

| Toolset | Tools |
|---|---|
| `frontend` | `frontend_scaffold`, `frontend_generate`, `frontend_add_page`, `frontend_add_component`, `frontend_add_form`, `frontend_install`, `frontend_build`, `frontend_lint`, `frontend_test`, `frontend_e2e`, `frontend_run`, `frontend_stop` |

**Generated frontend** (`<project>/frontend/`):
- **Stack:** React 18, React Router 7, Vite 8, TypeScript 5.6 and TanStack Query, tested with Vitest 5. A
  fresh install has 0 known vulnerabilities (`npm audit`).
- **API client:** generated from the OpenAPI contract, with one typed function per operation plus the
  matching types. It sends JSON and bearer tokens, refreshes the token once on 401, and turns 422 responses
  into per-field messages.
- **Metadata-driven pages:** `src/entities.meta.json` is generated from the data model and the CRUD
  endpoints. Generic pages render list, detail, create and edit screens from it:
  - list pages are sortable and paginated
  - forms validate input, and related records are picked from a dropdown
  - many-to-many links are picked in a multi-select (or typed as ids when the user can't list the target)
  - fields that belong to the signed-in user are filled in automatically and never editable
- **Auth:** sign-in and registration pages. Tokens are kept in sessionStorage. Pages and actions the user's
  role can't use are hidden; the server enforces the same rules.
- **Accessibility:** labelled fields, error messages linked to their inputs, a skip link, focus outlines,
  and light and dark themes.
- **Tests:**
  - Vitest and Testing Library cover the client, forms, permissions, and every entity's list and create
    pages.
  - The Playwright e2e test starts the real backend (fresh SQLite database, migrated and seeded) and the dev
    server. It signs up, browses every list, and creates every entity the default role may create.
- **Production:** ESLint, plus a Dockerfile that builds with Node and serves with unprivileged nginx. nginx
  adds a strict CSP and security headers, proxies `/api` to the backend, and falls back to index.html for
  client-side routes.

Regeneration follows the same safety rules as the backend:
- Edited files are reported as conflicts.
- `src/customRoutes.tsx` and pages added with `frontend_add_page` are never touched.
- Components from `frontend_add_component` (`src/components/custom/`, with a test) and forms from
  `frontend_add_form` (`src/components/forms/`) are written once and are yours. A form is react-hook-form
  with a zod schema built from the entity's field rules (required, max length, enum values, number, email
  and URL types), labelled inputs with accessible error messages, and tests for validation and submission;
  the first form adds react-hook-form, @hookform/resolvers and zod to package.json.

**Verified:** on the Bakery sample, the generated frontend builds with no type errors, has 0 lint problems,
and passes its 25 unit tests and the Playwright e2e test in Chromium against the real API. It was also
checked by hand in a browser: registration, creating an order, and role-hidden actions. Run the whole chain
with `SDLC_SLOW_TESTS=1 pytest -k frontend_works_end_to_end` (about 90 seconds).

**Limits:**
- The many-to-many multi-select offers the first 200 records (links to later ones stay selected). Detail
  pages show related records by name, looked up by id (records the user may not read stay `#id`).
- Only the default role is exercised end to end.

## Quality, testing and security

Every check is recorded as evidence: test runs, scan runs, normalised findings and defects. The two testing
gates read that evidence instead of taking anyone's word for it. Re-running a scan updates its findings by
fingerprint: new problems are added and ones that are gone are marked fixed.

| Toolset | Tools |
|---|---|
| `quality` | `quality_lint` (ruff, ESLint), `quality_format`, `quality_typecheck` (mypy, tsc), `quality_complexity`, `code_review` (git diff + open findings + checklist), `precommit_install`, `standards_get`, `findings_list`, `finding_triage` |
| `testing` | `test_run` (pytest with coverage, Vitest, Playwright), `test_report` (trend, pass rate, flaky candidates), `smoke_test`, `perf_test` (built-in async load test: rps, p50/p95/p99, error rate), `defect_create/update/list`, `defect_from_test_failure`, `test_plan_generate`, `test_cases_from_story`, `uat_checklist` |
| `security` | `sast_scan` (bandit or ESLint with eslint-plugin-security for the backend; ESLint with eslint-plugin-security plus XSS-sink rules over the frontend, `frontend/eslint.security.mjs`), `dependency_audit` (pip-audit, npm audit), `secret_scan` (built in; matched values are never returned), `sbom_generate` (CycloneDX 1.5), `security_headers_check`, `container_scan` (trivy when installed), plus the threat-model tools from Design |

**Gates now automated:**
- **implementation -> testing:**
  - every MUST story and every story in an active sprint is done
  - no designed endpoint is still the generated stub that answers 501 (`endpoints-implemented`)
  - lint and type checks clean on backend and frontend
  - unit tests green
  - backend coverage at or above `policy.coverage_min` (default 80%)
  - no open S1/S2 defects
- **testing -> staging:**
  - API and end-to-end tests green
  - dependency audit with no open vulnerability at or above `policy.block_on_severity`
  - SAST with no open high or critical issue
  - secret scan clean outside test code
  - no destructive migration the user hasn't confirmed (confirming one in `db_migrate` records it)

Accepting a risk or marking a false positive (`finding_triage`) needs a written reason and is the user's call.

**Verified:**
- **Bakery sample:** generated code is lint- and type-clean on both sides. Tests pass: backend 44/44 with
  94% coverage, frontend 22/22, and e2e. The smoke test passes. The load test ran 909 requests at p95 124 ms
  with no errors. SAST, dependency audit (0 vulnerabilities) and the secret scan are clean. Both gates pass
  without overrides.
- **From a clean project:** the same pipeline runs from scratch with
  `SDLC_SLOW_TESTS=1 pytest -k quality_pipeline_end_to_end` (about 2 minutes).

**Also:**
- **DAST:** `dast_scan` runs OWASP ZAP against a running environment.
- **Frontend SAST:** `sast_scan` also scans the frontend with eslint-plugin-security and rules
  against `dangerouslySetInnerHTML`, `innerHTML`, `insertAdjacentHTML`, `document.write` and `eval`.
- **Container scanning:** uses an installed trivy, or else runs the same pinned trivy image as the CI
  pipelines through Docker.
- **Load testing:** the load test runs from one machine. Use it against staging for realistic numbers.

## Version control, CI/CD and containers

| Toolset | Tools |
|---|---|
| `vcs` | `git_init`, `git_status` (shows which identity will author commits), `git_identity_set` (this repo only), `git_log`, `git_diff`, `branch_create` (`feature/TASK-012-title` from a task, story or bug), `commit`, `remote_add`, `git_push`, `pr_create`, `pr_status` (GitHub CLI), `codeowners_generate`, `branch_protection_recommendations` |
| `containers` | `dockerfile_check`, `compose_generate`, `compose_validate`, `k8s_manifests_generate` (Helm chart), `image_build`, `image_push`, `build_list` |
| `cicd` | `ci_generate` (GitHub Actions or GitLab CI), `ci_validate`, `ci_run_local`, `cd_strategy_set` |

**Commits:**
- Messages must follow Conventional Commits.
- The task key from the branch is added as `Refs: TASK-…`.
- Staged files are secret-scanned, and the commit is blocked (and unstaged) if a real secret is found.

**Pushing:** `git_push`, `pr_create` and `image_push` publish work, so they need confirmation.

**Pipeline** (`ci_generate`):
- **Backend:** ruff, mypy, migrations applied to a PostgreSQL service, and pytest with an 80% coverage floor.
- **Frontend:** lint, types, tests and build.
- **E2E:** Playwright.
- **Security:** gitleaks over the full history, pip-audit, bandit and npm audit.
- **Images:** built, scanned with trivy (failing on high or critical findings), and pushed to GHCR from main.
- **Deploys:** jobs for staging and for production. Production waits for the approval rules of the
  `production` environment. The deploy step uses the project's deploy provider (see Environments).

**Local run:** `ci_run_local` runs the same stages on this machine through the SDLC Forge tools and records
the result.

**Compose** (`compose_generate`):
- **Services:** PostgreSQL with a health check, a one-off `migrate` job that the backend waits for, the
  backend, and the nginx frontend.
- **Hardening:** every app container has a read-only filesystem, no new privileges, all capabilities dropped,
  and a tmpfs for /tmp.
- **Ports:** published on 127.0.0.1 by default.
- **Env files:** per-environment env files are git-ignored, with `.env.example` templates.

**Helm** (`k8s_manifests_generate`):
- **Deployments:** non-root, with a read-only root filesystem, probes and resources.
- **Migrations:** a pre-upgrade migration hook.
- **Also:** HPA, PodDisruptionBudget, NetworkPolicy, a TLS Ingress, and secrets from an existing Secret.

**Verified** on the Bakery sample:
- **Commit rules:** Conventional Commits are enforced, and the secret block works with a real-looking AWS key.
- **Compose:** `docker compose config` resolves both staging and prod.
- **Pipelines:** both pipelines pass validation.
- **Local run:** `ci_run_local` passes Dockerfiles, lint, types, all 67 tests and the security scans.

**Not verified here:**
- **Image builds** need Docker Desktop running (it wasn't). The `image_build` test runs automatically once
  it is.
- **actionlint** wasn't installed, so the built-in validator checked the workflow.
- **Helm templates:** `helm lint` and `helm template` run in `test_deploy_strategies.py` when helm is on
  PATH (it is skipped otherwise).
- **PostgreSQL:** the CI's backend tests against PostgreSQL first run in CI.
- **GitHub CLI:** `pr_create` and `pr_status` need `gh`.

## Environments, deployment and release

| Toolset | Tools |
|---|---|
| `environments` | `env_create`, `env_list`, `config_set`, `config_diff`, `feature_flag_set`, `secret_set`, `secret_generate`, `secrets_bootstrap`, `secret_list`, `secret_rotate`, `secret_delete`, `env_up`, `env_down`, `env_health`, `env_logs`, `db_backup_env`, `db_restore_env` |
| `deploy` | `deploy`, `promote`, `rollback`, `deploy_history` |
| `release` | `version_bump`, `release_create`, `release_candidate`, `release_approve`, `release_notes`, `release_publish`, `release_yank`, `hotfix_start`, `hotfix_finish`, `release_list` |

**Secrets:**
- **Encryption:** secrets are encrypted at rest with Fernet. The key comes from `SDLC_MASTER_KEY`, or a key
  file created in the server's state folder. Back that key up.
- **Never returned:** no tool returns a secret's value, only a fingerprint.
- **Generated unseen:** `secret_generate` and `secrets_bootstrap` create random values that nobody sees.
- **Kept out of logs:** values given to `secret_set` are redacted from the audit log and from command output.
- **Env files:** they're rendered only into git-ignored files.

**Deploying** (Docker Compose provider):
1. Reuse the recorded build for the version, or build it.
2. Back up PostgreSQL with `pg_dump`.
3. Start the stack; the migration job runs first.
4. Wait for every container to be healthy, then run the smoke test through the public URL.

If anything fails, it **rolls back automatically** to the last healthy version and verifies that version
with a smoke test too. The database is never rolled back automatically: the result names the pre-deploy
backup to restore if the schema changed.

**Protecting production:**
- Protected environments (prod) need confirmation and an approved release.
- `promote` deploys exactly the image IDs that are healthy in the source environment.

**Releases:**
- **Versioning:** SemVer from Conventional Commits; a Keep a Changelog section built from commits and fixed
  defects.
- **Candidates:** `v<version>-rc.N` deployed to staging.
- **Approval:** recorded only with the name of the person who signed off.
- **Publish:**
  - writes `release/<version>/`: client and internal notes, changelog, SBOMs, image IDs and `SHA256SUMS`
  - promotes the tested images to prod
  - tags `v<version>`

**Gates now automated:**
- **staging -> release:** staging healthy, a smoke test after the latest deploy, the performance target (when
  there's a performance NFR), UAT sign-off, and release notes plus changelog.
- **release -> maintenance:** checks that the release is live and healthy in prod (the rest of this gate
  is described under Operations).

**Verified on Docker:**
- **Real deploys:** a staging deploy (Postgres, migrations, backend, nginx frontend, all healthy, smoke test
  passing) and a release published to prod running the identical image that staging tested.
- **Safety rules:** promoting before approval was refused. A deliberately broken version was rolled back
  automatically. pg_dump backup and restore worked.
- **Secrets:** stayed out of the audit log.
- **Gates:** the staging -> release gate passed on that evidence.
- **Repeatable:** run it with `SDLC_SLOW_TESTS=1 pytest -k deploy_release_and_rollback` (about 4 minutes,
  Docker required).

**Also:**
- **Deploy strategies:** blue-green and canary (compose, ssh-vm, k8s) and Helm deploys (see Deploy
  strategies).
- **Other providers:** `ssh-vm`, `k8s`, `knative`, `aws-ecs`, `azure-aca` and `gcp-cloudrun` (see Deploy
  providers). The three cloud providers are implemented and verified against stubbed
  CLIs only; they go live once you log the CLI in.

## Operations, documentation, handover and governance

| Toolset | Tools |
|---|---|
| `ops` | `observability_setup`, `observability_up`, `observability_down`, `metrics_snapshot`, `slo_define`, `slo_report`, `incident_open`, `incident_update`, `incident_resolve`, `incident_list`, `postmortem_generate`, `backup_schedule`, `backup_up`, `backup_down`, `dr_drill`, `dependency_update_check`, `maintenance_report` |
| `docs` | `docs_generate`, `docs_site_build`, `api_docs_publish` |
| `handover` | `license_report`, `training_material`, `handover_package` |
| `governance` | `audit_export`, `policy_get`, `policy_set`, `compliance_checklist` |

**Monitoring:**
- **Metrics in the app:** the generated backend exposes Prometheus RED metrics at `/metrics`:
  `http_requests_total` and `http_request_duration_seconds` by method, route template and status, plus
  in-flight requests. Labels use route templates, so their number stays bounded.
- **Stack per environment:** `observability_setup` generates Prometheus (scraping the backend over the
  app's own network) and Grafana with a provisioned datasource and a RED dashboard. Grafana's admin password
  is generated into the vault; anonymous users can only view. Both bind to 127.0.0.1.
- **Alerts:** BackendDown, HighErrorRate (over 5% 5xx) and a multi-window fast-burn alert for every SLO.
- **SLOs:** availability (non-5xx share) or latency (share under a histogram bucket), optionally per route.
  `slo_report` shows each SLO's actual level and how much error budget is left. `metrics_snapshot` gives
  rate, errors and p95 per route, plus firing alerts.

**Incidents:** open with a severity (S1-S4) and impact, then update the timeline, mitigate and resolve with
a root cause and actions. `postmortem_generate` writes a blameless postmortem.

**Backups and disaster recovery:**
- **Scheduled backups:** `backup_schedule` runs `pg_dump` every N hours and prunes old dumps; `backup_up`
  starts it with a first dump straight away.
  - **compose:** a sidecar writing into `.sdlc/backups/`.
  - **ssh-vm:** the same sidecar on the host, joined to the app network; dumps stay in the environment's
    remote folder (`backups/`).
  - **k8s and knative:** a hardened CronJob writing to the PersistentVolumeClaim `db-backups`. A failed dump
    fails the Job. `interval_hours` divides 24 or is whole days.
  - **Off-site:** with `offsite_configure`, new dumps are also copied to the bucket wherever the target can
    reach it. A real S3 endpoint is reachable from anywhere; this machine's MinIO is reachable from Docker
    Desktop's cluster, but not from an SSH host.
  - **Managed cloud platforms** (aws-ecs, azure-aca, gcp-cloudrun) are refused: use their own automated
    database backups.
- **Restore drills:** `dr_drill` restores a backup into a throw-away PostgreSQL container and checks the
  Alembic version and row counts. It compares them with the live database, measures RTO and RPO, and then
  removes the container. Production is never touched.
- **Safe deploys to stopped environments:** a deploy to a stopped environment now starts its database
  first, so the pre-deploy backup still runs.

**Docs and handover:**
- **Generated docs:** `docs_generate` writes the README, runbook (services, alerts, backups, incident
  process, common problems), a user manual per entity, developer onboarding, CONTRIBUTING, SECURITY and a
  Redoc API reference with the spec embedded.
- **Docs site:** `docs_site_build` builds a searchable MkDocs Material site.
- **License report:** `license_report` lists the licenses of shipped dependencies and flags strong
  copyleft and unknown ones.
- **Handover package:** `handover_package` zips everything a client needs:
  - docs, training, architecture, ADRs, threat model and compliance checklists
  - release notes, changelog, SBOMs and the deploy tree (compose, monitoring config, Helm)
  - an environment checklist with secret names only, test and security evidence, known issues, contacts
    and UAT sign-off
  - `SHA256SUMS`

  Rendered env files, database dumps and keys are never included.
- **Git hygiene:** backups, exports and build output are added to the project's `.gitignore`.

**Governance:**
- **Policy:** `policy_set` overrides gate policy per project: coverage minimum, blocking severity,
  monitored environment, and the backup, DR-drill and handover requirements. Relaxing a gate needs
  confirmation, and every change is kept with its reason.
- **Compliance checklists:** `compliance_checklist` scores GDPR, SOC 2 (lite) and ISO 27001 Annex A (lite)
  controls against recorded evidence. It covers authentication, Argon2, access control, secrets, scans,
  SBOM, tests, change management, monitoring, backups, restore drills, incidents, detected personal data
  and erasure endpoints. Controls that need a person are marked manual. This is a readiness check, not a
  certification.
- **Audit export:** `audit_export` writes the redacted audit trail as JSONL or CSV.

**Gate release -> maintenance** (no longer a manual override):
- the release is live and healthy in prod
- no open S1/S2 incidents
- monitoring is configured
- scheduled backups are set up
- a successful DR drill within 30 days
- a complete handover package for the current version, with UAT sign-off

**Verified on Docker with the Bakery sample:**
- **Upgrade:** regenerated with metrics (45/45 backend tests, 95% coverage) and released as 0.2.0 through
  staging to prod.
- **Monitoring:** Prometheus scraped the prod backend and Grafana showed live per-route rates, 4xx ratio,
  latency quantiles and `up`. `metrics_snapshot` and `slo_report` read the same data.
- **Backups:** the backup sidecar took a dump. The DR drill restored it in about 3.5 s and reported a row
  added after the backup as drift from live.
- **Lifecycle:** an incident went from open to postmortem. Docs, the docs site, licenses, training and a
  55-file handover zip were generated, with no env files or dumps inside. Compliance checklists ran.
- **Gate:** the project advanced to `maintenance` with every gate rule passing.
- **Repeatable:** run the drill with `SDLC_SLOW_TESTS=1 pytest -k dr_drill` (Docker required).

**Also:**
- **Alert delivery:** Alertmanager with receivers (`alert_receiver_add`, `alert_test`).
- **Off-site backups, uptime probes, monitoring and scheduled backups of ssh-vm/k8s environments:** see
  Deploy strategies.

## Deploy providers, integrations and stack packs

| Toolset | New tools |
|---|---|
| `core` | `job_start`, `job_status`, `job_list`, `job_cancel` |
| `security` | `dast_scan` (replaces the stub), `owasp_asvs_checklist` |
| `ops` | `alert_receiver_add`, `alert_receiver_list`, `alert_receiver_remove`, `alert_test` |

**Background jobs:** `job_start(tool_name, arguments)` runs any enabled tool as a background task and
returns at once, so long work (deploy, `release_publish`, test runs, DAST) doesn't hit a client timeout.
- **Same rules:** arguments are validated as for a normal call, confirmation tokens work the same way, and
  every job is audited with the actor `background-job`.
- **Following a job:** `job_status` can wait up to 120 s.
- **Cancelling:** `job_cancel` stops the job and kills the commands it started.
- **Lifetime:** jobs live in memory, so a server restart forgets them.

**DAST:** `dast_scan` runs OWASP ZAP in a container on the environment's own network.
- **Modes:**
  - `baseline` spiders the web app and reports passive issues.
  - `api` imports the backend's OpenAPI document and sends active attack payloads. It's refused on
    protected environments.
- **Findings:** recorded per mode and environment, so a re-scan closes what was fixed. ZAP's own "out of
  date" notice is ignored.
- **Gate:** staging -> release gets a `dast-clean` rule (no open high-risk DAST findings). A project can
  turn it off with `policy_set require_dast false`, which needs confirmation.

**OWASP ASVS:** `owasp_asvs_checklist(level=1|2)` scores ASVS 4.0 controls from recorded evidence and
writes `docs/compliance/asvs-l<level>.md`. The same frameworks are available through
`compliance_checklist`. Evidence includes:
- Argon2 password hashing, lockout, the token refresh flow, access control on writes
- schema validation, central error handling, structured logs
- dependency and container scans, SBOM, security headers, the Dockerfile check, DAST
- the threat model, monitoring and backups

**Alert delivery:** monitoring now includes Alertmanager.
- **Wiring:** Prometheus forwards its alerts to it; each environment has its own config.
- **Receivers:** `alert_receiver_add` adds a webhook, Slack or e-mail receiver. Webhook URLs and SMTP
  passwords are stored encrypted in the vault, rendered into a git-ignored `secrets/` folder that
  Alertmanager reads with `url_file` and `password_file`, and never returned.
- **Testing:** `alert_test` fires a labelled test alert and confirms Alertmanager accepted it.

**Generated-app hardening** (found by the first DAST run on the Bakery sample):
- **Security headers:** nginx drops server-level `add_header` in any `location` that sets its own
  `Cache-Control`, so `/` and `/assets/` were served without them. Every such location now repeats them.
  Also added: Permissions-Policy, COOP/COEP/CORP, and CSP `form-action` / `object-src`.
- **Integer ids:** they're bounded to PostgreSQL `INTEGER` (`IntId`), so a huge id returns 422 instead of
  a 500.

**Delivery safety:**
- **No stale images:** deploying the current version refuses to reuse images if that component's source
  changed since they were built. Promotions (exact image ids) and rollbacks (older versions) are
  unaffected.
- **Version bumps:** `version_bump` moves past an unreleased current version instead of proposing it
  again.
- **Git hygiene:** DAST reports and Alertmanager secrets are git-ignored, and both are kept out of the
  handover zip.

**Verified on Docker with the Bakery sample:**
- **DAST:** baseline and API scans ran as background jobs. The first scan found missing headers and a
  500 on a huge id. After the fixes were deployed as 0.2.2, both scans came back clean and the earlier
  findings were marked fixed.
- **Alerts:** the stale-image guard refused to redeploy changed code under 0.2.1. A test alert and a real
  `BackendDown` (the prod backend stopped for about 80 s) both reached a webhook receiver.
- **ASVS:** L1 and L2 checklists ran against the sample.

### Deploy providers

`deploy`, `promote` and `rollback` keep the delivery policy: gates, build once, promotion by image id,
pre-deploy backup, smoke test and automatic rollback. A provider only implements the contract `check`,
`ship`, `up`, `status`, `logs`, `down`, `backup` and `restore`. Contract tests run the whole policy
against a fake provider.

| Provider | Target | Images | Configure with |
|---|---|---|---|
| `compose` | Docker Compose on this machine | built here | (default) |
| `ssh-vm` | the same compose files on a Docker host over SSH | `docker save` -> scp -> `docker load`, skipped when the host has the same layers | `env_ssh_configure` |
| `k8s` | plain manifests applied with kubectl | shared on Docker Desktop (kind and kubeadm), otherwise from your registry (`image_push`, `REGISTRY`) | `env_k8s_configure` |
| `knative` | Knative Serving + Kourier (the open-source engine behind Cloud Run) on a Kubernetes context | as `k8s` | `env_knative_configure` (`install=true` installs Knative) |
| `aws-ecs` | Amazon ECS on Fargate via the `aws` CLI | pushed to ECR | `env_aws_ecs_configure` |
| `azure-aca` | Azure Container Apps via the `az` CLI | pushed to ACR (`az acr login`) | `env_azure_aca_configure` |
| `gcp-cloudrun` | Google Cloud Run via the `gcloud` CLI | pushed to Artifact Registry | `env_gcp_cloudrun_configure` |

**ssh-vm:**
- **Files on the host:** compose files and the rendered env file (mode 600) are copied to
  `~/sdlc-forge/<project>-<env>`, and every compose command runs there.
- **Unchanged tools:** health, logs, `pg_dump` backups and restores (dumps travel over scp) and the DR
  drill's live comparison all work.
- **SSH safety:**
  - Host keys are trusted on first use, then pinned in the project's `.sdlc/ssh/known_hosts`; your
    `~/.ssh` is never touched.
  - Batch mode only, with keys or an agent.
  - Remote commands are shell-quoted.
  - The runner refuses ssh/scp options that run local programs (`ProxyCommand`, `LocalCommand`, `-F`, scp
    `-S`).
- **Image identity:** checked by layer digests, because image ids differ between Docker's containerd and
  classic image stores.

**k8s:**
- **What a deploy creates:**
  - a namespace per environment
  - PostgreSQL as a StatefulSet with a volume claim
  - a migration Job per version (waits for the database)
  - backend and frontend Deployments: non-root, read-only root, all capabilities dropped, readiness and
    liveness probes, rolling updates with no unavailable pods
  - a public Service: a LoadBalancer on real clusters (`expose=loadbalancer`). On `docker-desktop` it's the
    default `expose=port-forward`: a ClusterIP plus a managed `kubectl port-forward` on
    `127.0.0.1:<public_port>`, restarted after each rollout and stopped by `env_down`. Docker Desktop's kind
    mode gives LoadBalancers an address on its internal network that this machine can't reach.
- **Secrets:** built from the vault and sent to kubectl on stdin. They never touch disk and never go in
  the ConfigMap (including `DATABASE_URL`, which embeds the password).
- **Explicit context:** every call names the configured context, whatever kubectl's current context is.
- **Local images on `docker-desktop`:** containers running locally built `local/...` images use
  `imagePullPolicy: Always` (they come through Docker Desktop's mirror of the local engine), so a rebuilt tag
  never runs the node's cached copy. Other clusters pull versioned tags from a registry with `IfNotPresent`.
- **Blue-green colors:** each color gets a `backend-<color>` Service, and its frontend pods resolve `backend`
  to it (`hostAliases`), so a new color's frontend starts and is checked against its own backend before
  the shared `backend` and public Services switch to it, as on compose.

**knative:**
- **Install:** `env_knative_configure install=true` (needs confirmation) applies the official release
  manifests of Knative Serving and net-kourier (1.24.1/1.24.2 on Kubernetes 1.35+, 1.23.1/1.23.2 on 1.34:
  the newest release the cluster can run; older clusters get a clear error) and sets the ingress class, the domain
  (`127.0.0.1.sslip.io` on local clusters: public wildcard DNS answering 127.0.0.1, Knative's own quick-start
  choice), emptyDir support and, on local clusters only, no tag-to-digest resolution for Docker Hub names
  (locally built `local/...` images are not in a registry). Idempotent.
- **What a deploy creates:** the `k8s` provider's namespace, ConfigMap, Secret (stdin) and PostgreSQL
  StatefulSet; the migration Job, which must finish first; then Knative Services `backend` and `frontend`
  with named revisions (`backend-v1-2-0-<fingerprint>`) and 100% of the traffic pinned to them.
  `min_scale=0` (default) lets idle services scale to zero.
- **Health:** `env_health` makes its HTTP checks first (they wake services scaled to zero), then lists the
  pods. Pods of revisions that take no traffic (a failed release that was rolled back) are left out, and a
  pod still starting counts as healthy when Knative reports its revision Ready.
- **Rollback is a traffic switch:** when the target version's revisions still exist and are ready, only the
  traffic moves; no pods are replaced and no migration runs.
- **Frontend -> backend:** the generated nginx proxies to `http://backend:8000`; Knative routes by host
  name, so a copy of the project's nginx.conf with the upstream `backend.<ns>.svc.cluster.local` is mounted
  from a ConfigMap. Frontend calls follow the backend's traffic split and wake it from zero.
- **Public URL:** `http://frontend.<ns>.<domain>[:<public_port>]`; on Docker Desktop a managed
  `kubectl port-forward` of the Kourier gateway serves it on 127.0.0.1.
- **Down:** Knative has no stopped state, so `env_down` (with confirmation) deletes the services and stops
  the database, keeping its volume.

**aws-ecs, azure-aca, gcp-cloudrun** (shared design in `services/cloud.py`):
- **Credentials:** only the CLI's own login state (`aws sso login`, `az login`, `gcloud auth login`). Nothing
  is stored; the runner passes through only the variables that point at the CLIs' config folders.
- **Database:** a managed PostgreSQL you create (RDS, Azure Database for PostgreSQL flexible server, Cloud
  SQL), named with `db_host`; user, database and password are the environment's usual vault values. Running
  PostgreSQL inside a serverless platform would put data on ephemeral or network storage, so it is not
  offered. `env_down` never deletes the database.
- **Per deploy:** images pushed to the cloud registry; secrets into Secrets Manager (one JSON secret) /
  Container Apps secrets / Secret Manager (one secret per key, sent on stdin, new version only on change);
  the migration as a one-off Fargate task / Container Apps job / Cloud Run job that must succeed; then the
  services. Spec files (task definitions, YAML) exist in `.sdlc/tmp` only for the CLI call that reads them.
- **Frontend -> backend:** ECS Service Connect names the backend `backend:8000`, so nginx works unchanged;
  Container Apps and Cloud Run mount a rewritten nginx.conf from a secret volume.
- **Health:** ECS `services-stable` + deployment circuit breaker; revision provisioning/health on Container
  Apps; revision readiness on Cloud Run; then `/healthz` on the public URL.
- **Rollback:** ECS updates the services to the remembered task definitions of that version; Container
  Apps re-activates the old revisions and moves the traffic; Cloud Run runs `update-traffic`. No migration.
- **Backups:** a one-off task/job in the app's network (the database is usually private) runs a small
  helper (`alpine`/`google-cloud-cli:alpine` + `postgresql16-client`) that streams `pg_dump` into the
  `backup_bucket` (S3 / blob container / GCS) with the task's own identity; this machine downloads it with
  the CLI and deletes the object. Restore is the reverse.
- **Runner rules:** mutating subcommands need confirmation; `--debug`, `--endpoint-url`, `--no-verify-ssl`,
  `--log-http`, `--impersonate-service-account` and similar are refused, as are commands that print tokens
  or secrets or administer identities (`aws iam`, `az account get-access-token`, `gcloud auth
  print-access-token`, `secrets versions access`, ...). The ECR login token goes from `aws` to `docker login`
  on stdin and never reaches a log.
- **Status:** implemented, verified against stubbed CLIs (`tests/integration/test_phase9_cloud_providers.py`:
  full contract, rollback without migration, backup/restore, error paths, policy); live once you log the
  CLI in. There are no cloud accounts here.

Scheduled-backup sidecars and in-network DAST still need the `compose` provider; they refuse others with
a clear message. Monitoring runs next to compose, ssh-vm, k8s and knative environments (see Deploy strategies
below); on aws-ecs, azure-aca and gcp-cloudrun `observability_setup` refuses and points to the platform's own
monitoring (CloudWatch, Azure Monitor, Cloud Monitoring).

Deploy strategies per provider (`cd_strategy_set` reports whether a strategy is carried out, and the
deployment record shows the one used): compose and ssh-vm recreate, blue-green or canary; k8s rolling, blue-green or
canary (rolling with `renderer=helm`); knative, azure-aca and gcp-cloudrun always blue-green (a new revision
beside the old one, traffic moved once it is ready, rollback moves it back); aws-ecs rolling (new tasks
before old ones stop, with the circuit breaker).

**Verified:** an `ssh-vm` environment of the Bakery sample was deployed to a throw-away docker-in-docker
host over SSH.
- **First deploy:** images were shipped and their layers verified; migrations ran, everything was healthy
  and the smoke test passed through the published port.
- **Redeploy:** it skipped shipping and took a remote pre-deploy backup.
- **Data:** backup and restore over SSH worked, and the DR drill compared row counts with the live VM.
- **Repeatable:** `SDLC_SLOW_TESTS=1 pytest -k ssh_ship_to_a_real_docker_host` repeats the SSH part.

**Verified on Kubernetes:** the same sample was deployed to Docker Desktop's Kubernetes (kind, v1.34.3).
- **Deploy:** migrations ran as a Job, the pods were healthy, and `/healthz`, `/readyz` and the smoke test
  passed through the forward.
- **Data:** logs, `pg_dump` backup and restore (via `kubectl exec`/`cp`), and a DR drill from the cluster's
  backup worked.
- **Upgrades:** a rolling update to 0.2.1, then `rollback` to 0.2.2.
- **Bugs fixed along the way:**
  - pod status is read with a narrow jsonpath query (full pod JSON contains token-like keys that the
    output redactor masks)
  - backup file names are unique within a second, and restore refuses if its safety backup would touch the
    dump being restored

### Deploy strategies, Helm, off-site backups and monitoring of remote environments

`cd_strategy_set` picks the strategy per environment; `deploy`, `promote` and `rollback` carry it out with
the same gates, build-once images, pre-deploy backups, smoke tests and automatic rollback. A provider that
doesn't support the chosen strategy falls back to its default and says so in the deployment's steps.

| Strategy | compose / ssh-vm | k8s |
|---|---|---|
| `recreate` (default) | stop, then start (seconds of downtime) | rolling update |
| `rolling` | recreate | rolling update with no unavailable pods |
| `blue-green` | two colors behind a generated nginx edge proxy | two Deployments, Service selector switch |
| `canary` | the new color takes a share of traffic at the edge, promoted after metrics analysis | canary Deployment, weighted by replicas, promoted after metrics analysis |

**Blue-green on compose and ssh-vm** (`deploy/compose.bluegreen.yaml`, generated on each deploy):
- **Layout:** one compose project holds the database, an edge proxy (`nginx-unprivileged`) that owns the
  public port, and the app twice, `blue` and `green`. Each color has its own network on which its backend is
  called `backend`, so the frontend's `/api` proxy always reaches its own color.
- **A deploy:** runs the migrations once, starts the new version in the idle color, waits until it is
  healthy and answers `/healthz` and `/readyz` from inside the edge's network, then switches the edge (a
  file in its tmpfs and `nginx -s reload`, no dropped connections). Responses carry `X-Deploy-Color`.
- **Rollback:** the old color keeps running, so the automatic rollback after a failed smoke test, and
  `rollback` to the version it runs, are a switch. A color that never became healthy is removed; it never
  took traffic.
- **Migrations:** both versions share one database while the old color stays ready, so migrations must be
  backward compatible (expand now, contract in a later release). `cd_strategy_set` says so.
- **State:** the live color and each color's version are in the environment config and rendered into the env
  file (`LIVE_COLOR`, `BLUE_TAG`, `GREEN_TAG`), so `env_up` and restarts come back on the same color.

**Canary on compose and ssh-vm** (the same two-color layout):
- **A deploy:** starts the new version in the idle color (migrations once, health and `/healthz` and
  `/readyz` checks, as for blue-green). The edge then sends it `canary_weight` percent of requests (nginx
  `split_clients` on the request id) and the rest to the live color.
- **Analysis:** after the smoke test the deploy sends probe traffic to the canary and reads its backend's own
  `/metrics`. It checks the 5xx ratio (`canary_max_error_ratio`) and that the canary's services are still
  healthy.
- **Promotion:** all traffic moves to the canary's color; the old color keeps running for an instant
  rollback.
- **Failure:** the automatic rollback sends all traffic back to the live color and removes the canary's
  services.
- **First deploy:** a first deploy, or a version that already runs, behaves like blue-green.
- **Restarts:** the split lives in the edge's tmpfs, so a restarted edge serves only the live color.

**Blue-green and canary on k8s** (renderer `kubectl`):
- **Blue-green:** Deployments `backend-blue`/`backend-green` (and the frontends). The idle color is rolled
  out and probed through the API server's pod proxy; then the `backend` and `public` Services switch their
  selector in one `kubectl apply`, and the port-forward is restarted.
- **Canary:** the first deploy creates `*-stable` Deployments. Later deploys add `*-canary` Deployments with
  the new version; the Services select both, so the canary's traffic share is its share of the replicas
  (`canary_weight`, default 20%: one canary pod per four stable pods, at least one). After the smoke test the
  deploy sends probe traffic to the canary pods, reads their own `/metrics` through the pod proxy and checks
  the 5xx ratio (`canary_max_error_ratio`, default 5%) and restarts. It then promotes (the stable track rolls
  to the new version, the canary goes away) or fails, and the automatic rollback deletes the canary; the
  stable track was never touched. ingress-nginx canary annotations aren't used, because a local cluster
  usually has no ingress controller; replica weighting works everywhere.
- **Port-forward caveat:** a `kubectl port-forward` sticks to one pod, so on `docker-desktop` with
  `expose=port-forward` users never see the canary through the forward. The analysis talks to the canary
  pods directly, so it still works. With `expose=loadbalancer` the Service balances across both tracks.

**Helm** (`env_k8s_configure renderer=helm`):
- **Install:** the database (StatefulSet, ConfigMap, Secret from the vault) is still applied with kubectl;
  the application is the generated chart (`k8s_manifests_generate`, created on first use), installed with
  `helm upgrade --install --wait` and Helm's own rollback on failure (`--atomic`; `--rollback-on-failure`
  on Helm 4). Values go to `deploy/helm/values-<env>.yaml` (no secrets). Objects of the kubectl layout are
  removed first, because Helm refuses to adopt them.
- **Rollback:** the automatic rollback after a failed smoke test and `rollback` use `helm rollback` to the
  newest revision that ran that version (nothing to do when Helm already rolled the failed upgrade back).
- **Chart changes:** explicit `runAsUser` (the images' users are not numeric), an optional
  `existingConfigMap`, a migration hook with a writable `/tmp`, a `backend` Service alias for the
  frontend's `/api` proxy, and an optional `public` Service for clusters without an ingress controller.
- **Runner:** `helm install|upgrade|uninstall|rollback` need confirmation; `helm plugin` and
  `--post-renderer` (both run local programs) are refused.
- **Strategies:** Helm upgrades are rolling updates; blue-green and canary use the kubectl renderer.
- **helm itself** isn't bundled: install it from https://github.com/helm/helm/releases (or
  `winget install Helm.Helm`). The chart test (`helm lint`, `helm template`) and the Helm part of the live
  k8s test skip without it.

**Off-site backups** (`offsite_configure`, `offsite_list`, `offsite_push`, `dr_drill source="offsite"`):
- **Target:** any S3-compatible service: AWS S3, Backblaze B2, Cloudflare R2, Wasabi, Garage, SeaweedFS, or
  another MinIO. Without `endpoint`, a managed MinIO server runs in one container on this machine
  (`sdlc-forge-minio`, data in a named volume, API on 127.0.0.1:19000, console on :19001, generated root
  credentials kept encrypted next to the vault key). MinIO Inc. stopped publishing community images in 2025,
  so the default image is the community-maintained build of the same AGPL code (`pgsty/minio`);
  `server_image` takes any MinIO-compatible image.
- **Client:** rclone (MIT) in a throw-away container, so there's nothing to install. Credentials are the
  environment secrets `OFFSITE_ACCESS_KEY` / `OFFSITE_SECRET_KEY` and reach rclone as environment variables,
  never on a command line or on disk. They're kept out of the Kubernetes ConfigMap and Secret.
- **What is copied:** every `db_backup_env` and pre-deploy backup right after it's taken (a deploy step
  `offsite`). Scheduled backups (`backup_schedule`) get an rclone companion that copies new dumps every five
  minutes. Layout: `s3://<bucket>/<prefix>/<env>/<env>-<utc>.dump`.
- **Retention:** off-site copies older than `keep_days` are deleted after each copy. This works on services
  without lifecycle rules.
- **DR:** `dr_drill source="offsite"` downloads the newest (or the named) dump from the bucket and restores
  it into a scratch database. RPO comes from the UTC stamp in the file name.

**Uptime probes:** the observability stack now includes the Prometheus blackbox exporter.
- **What is probed:** every environment's public URL and its `/healthz` (job `uptime`, label `env`). URLs on
  this machine's 127.0.0.1 are probed as `host.docker.internal`.
- **Alerting:** `UptimeProbeFailed` fires after a minute of failed probes, and the Grafana dashboard has
  uptime and probe-duration panels.
- **Per-environment config:** the Prometheus config is now per environment
  (`deploy/observability/prometheus/<env>/`, compose file `deploy/compose.observability.<env>.yaml`).
  Backends are found with DNS service discovery, so both blue-green colors are scraped.

**Monitoring next to remote environments:** the stack always runs beside the application, so metrics stay
in the environment's network and no metrics endpoint is exposed.
- **ssh-vm:** the compose stack runs on the remote Docker host, joined to the app network there.
  Prometheus, Grafana and Alertmanager listen on the host's 127.0.0.1 only. This server reaches them through
  a managed `ssh -N -L` tunnel on the same local ports a local stack would use, so `metrics_snapshot`,
  `slo_report` and the alert tools work unchanged. No port is opened on the host. Other environments' local
  URLs are not probed from there.
- **k8s:** the stack runs as Deployments in the environment's namespace, built from the same generated
  files (ConfigMaps; receiver secrets and the Grafana password as Secrets, applied on stdin). Prometheus
  discovers the backend pods through the Kubernetes API with its own read-only ServiceAccount (pods in that
  namespace) and scrapes every replica's `:8000/metrics`, labelled by track. It also probes the in-cluster
  `public` Service. Local access is through managed `kubectl port-forward`s. Running Prometheus outside the
  cluster was rejected: it would need a long-lived ServiceAccount token on this machine.
- **Backup sidecars and DAST:** these still need the `compose` provider.

### Tracker sync (GitHub Issues)

| Toolset | Tools |
|---|---|
| `tracker` | `tracker_link`, `tracker_status`, `tracker_push`, `tracker_pull`, `tracker_comments` |

User stories and defects can be mirrored as GitHub Issues through the GitHub CLI.
- **Off by default:** the `tracker` setting is `"internal"`, and then every sync tool refuses. Turn it on
  with `[providers] tracker = "github"` in `sdlc-forge.toml` (or `SDLC_PROVIDERS__TRACKER=github`); the
  `tracker` toolset is then enabled automatically. `gh` must be installed and logged in (`gh auth login`);
  to use `GH_TOKEN` instead, add it to `runner.extra_env_passthrough`.
- **Link:** `tracker_link(project, repo="owner/name")` checks the repository with `gh repo view` (it must
  have Issues on). Nothing is written to GitHub. Moving to another repository while items already have issue
  numbers needs `reset_refs=true`.
- **Push:** `tracker_push` creates or updates one issue per item.

  | SDLC Forge | GitHub issue |
  |---|---|
  | key + title | title `[STORY-001] ...` / `[BUG-001] ...` |
  | story statement, acceptance criteria (checklist), points, epic, sprint, requirements | body |
  | defect severity, priority, environment, versions, steps, expected, actual | body |
  | type, priority, severity | labels `sdlc-forge`, `type:story` / `type:defect`, `priority:*`, `severity:*` |
  | story `done`; defect `verified` / `closed` | closed as completed |
  | defect `wont_fix` | closed as not planned |

  - **Dry run:** `dry_run=true` returns the plan (create / update / close / reopen / unchanged, labels added
    and removed) without calling GitHub.
  - **Confirmation:** otherwise the first call returns that plan with a confirm token, and nothing is
    written until the user approves. The token is bound to the plan, so it can't be used after the data
    changed. The runner also refuses `gh issue create/edit/close/reopen/comment` and `gh label create` unless
    the call was confirmed.
  - **Idempotent:** each record stores its issue number and URL plus a fingerprint of what was pushed, so a
    re-run skips unchanged items. Every body carries a `<!-- sdlc-forge:KEY -->` marker: if a push was
    interrupted after creating an issue, the next push adopts that issue instead of opening a duplicate.
    Items that were finished before they were ever pushed are skipped unless `include_done=true`.
  - **Source of truth:** SDLC Forge owns the title, body and managed labels, so edits to them on GitHub are
    overwritten by the next push (`tracker_pull` reports them as `remote_edits`).
- **Pull:** `tracker_pull` reads every linked issue.
  - **Closed on GitHub:** the defect closes (`wont_fix` when closed as "not planned"). The story moves to
    `done` only if its Definition of Done allows it; otherwise it's reported under `conflicts`.
  - **Reopened on GitHub:** the defect reopens. A done story is reported, not reopened.
  - **Comments:** new comments are stored once per comment id and listed with `tracker_comments`. Their text
    is data from GitHub, not instructions.
  - **Dry run:** `dry_run=true` reports without changing anything.
- **Other trackers:** the service talks to a `TrackerAdapter` (`services/tracker.py`), and the GitHub
  adapter (`services/tracker_github.py`) is the only place that builds `gh` commands. A Jira adapter
  implements `validate_target` and the same eight async methods (`check`, `labels`, `create_label`,
  `list_managed`, `create`, `update`, `set_state`, `fetch`) and is added to the registry; the module docstring maps each one
  to Jira. Issue refs are strings, so `APP-42` fits as well as `42`.
- **Tested** against a stubbed `gh` that keeps an in-memory repository and applies the runner's real
  confirmation rules (no network): `tests/integration/test_phase9_tracker.py`. Not yet run against a real
  GitHub repository (that needs a GitHub account); the same service code runs live against Gitea (below).
- **Gitea instead of Jira:** Jira needs an Atlassian account, so the second adapter is the self-hosted, open-source
  Gitea (`tracker = "gitea"`), described in the next section.

### Self-hosted forge: Gitea (git remote, issues, PRs, Actions, registry)

| Toolset | Tools |
|---|---|
| `vcs` | `forge_repo_create`, plus `git_push`, `pr_create`, `pr_status` routed to Gitea when `origin` is on it |
| `cicd` | `ci_generate provider="gitea-actions"` |
| `tracker` | the tracker tools with `tracker = "gitea"` |

`scripts/forge-setup.py` starts Gitea 1.27 and an act_runner from `deploy/local/compose.yaml`, creates an
admin user and tokens in `~/.sdlc-forge/`, and logs Docker in to Gitea's container registry. Then:
- **Repository:** `forge_repo_create` creates the project's repository (private by default), sets `origin`,
  and stores the registry login as the Actions secrets the pipeline uses. Pushes send the API token through
  git's `GIT_CONFIG_*` environment, never on the command line or in `.git/config`.
- **Issues:** the Gitea adapter (`services/tracker_gitea.py`) maps labels to ids and represents "closed as not
  planned" (which Gitea lacks) with a `not-planned` label. Every write goes through `services/gitea.py`, which
  refuses POST/PATCH/PUT/DELETE without the user's confirmation and only talks to `providers.gitea_url`.
- **Pull requests:** `pr_create` / `pr_status` use Gitea's API (`pr_status` also lists recent CI runs).
- **CI:** the GitHub Actions pipeline adapted for act_runner: Gitea registry, the gitleaks binary, Trivy from
  its image (trivy-action's setup step sends the job token to github.com), `upload-artifact@v3`, and
  production deploys only from a manual run on `main`.
- **Image hygiene:** generated runtime images apply OS security updates at build time (`apt-get upgrade` /
  `apk upgrade`) and the frontend serves from `nginx-unprivileged:1.31-alpine`; the scan blocks on fixable
  HIGH/CRITICAL findings, and older bases failed it (7 findings in the backend, 78 in the frontend).
- **Gitleaks config:** the code writer adds a `.gitleaks.toml` to generated projects. It extends the default
  rules and ignores only `.sdlc/generated.json`, whose file hashes (next to names like `auth.py`) were
  reported as API keys, so every generated project with auth failed its secret scan.
- **Verified live** on the Bakery sample:
  - repository created and pushed;
  - every job green on Gitea Actions: backend, frontend, Playwright e2e, security, image build/scan/push
    (both images in the Gitea registry) and the staging deploy;
  - stories and defects pushed as issues, then closes and comments pulled back.

  `tests/integration/test_phase10_gitea.py` covers this against an in-process fake Gitea, plus a live round
  trip with `SDLC_SLOW_TESTS=1`.

Setup, service mode and the Linux equivalent are in [docs/going-live.md](going-live.md).

GitHub Issues and Gitea sync (above), the backend and frontend pack interfaces, and the Django, Express
and Next.js packs (below) are all available. The extension guide is
[docs/extending.md](extending.md).

### Stack packs

The backend is generated by a **stack pack** chosen by the project's preset: `fastapi` (FastAPI, SQLAlchemy
2.0, Alembic), `django` (Django 5.2, Django REST framework, Django migrations) or `express` (Express 5 +
TypeScript, Knex, zod), with the presets `django-react-postgres`, `django-postgres-api`,
`express-react-postgres` and `express-postgres-api`. All packs generate the same HTTP contract from the same
design: paths, operation ids, schemas, error shapes, auth and roles, `/healthz`, `/readyz` and `/metrics`.
The React frontend, OpenAPI drift check, smoke tests, compose/Helm/CI generation, migration review,
governance evidence and gates work with any of them. Shared code calls the pack through `BackendPack`
(`services/packs/`) and never branches on the framework. [docs/stack-packs.md](stack-packs.md)
describes the interface and how to write a new pack.

Verified for Django: a generated sample passes its own suite (46 tests, 92% coverage), ruff, mypy and
bandit; the live OpenAPI document matches the design; the Playwright e2e passes against it; and it deploys
with the compose provider (Postgres, migrate job, healthy services, smoke test green).

Verified for Express: a generated sample passes its own vitest + supertest suite (56 tests, about 87% line
coverage), tsc, ESLint (typescript-eslint strict), Prettier and eslint-plugin-security; the live OpenAPI
document matches the design; Knex migrations are created, reviewed (a destructive change needs
confirmation), applied and rolled back; and it deploys with the compose provider (Postgres, migrate job,
healthy services, smoke test green). The Node toolchain (npm, vitest, ESLint, Prettier, tsc, `npm audit`)
comes from `NodeBackendPack`, so another Node framework only adds its templates and code generators.

The frontend is generated by a **frontend pack**: `react` (React 18 + Vite + TypeScript, nginx in production,
the default) or `nextjs` (Next.js 16 App Router + TypeScript, the standalone Node server in production), with
the presets `fastapi-nextjs-postgres` and `django-nextjs-postgres`. Both packs generate the same typed API
client (from `openapi.yaml`), entity metadata and app settings from the same design and share the generic
page code (forms, field validation, many-to-many pickers, auth context), so the pages, role-aware UI, unit
tests and the Playwright e2e behave the same. The Next.js pack routes pages through the file system
(`src/app/[entity]/…`), forwards `/api`, `/healthz` and `/readyz` to the backend with route handlers that
read `BACKEND_URL` at request time, and sets the React pack's nginx headers in `src/proxy.ts` with a
per-request CSP nonce (`script-src 'self' 'nonce-…' 'strict-dynamic'`). Frontend tools, compose, Helm,
Kubernetes, CI and DAST call the pack through `FrontendPack` and never branch on the framework; the React
pack's generated output did not change.

Verified for Next.js against the FastAPI backend: the generated app lints clean, passes its unit tests
(Vitest + Testing Library, including the security headers and the API forwarder), type-checks and builds,
the Playwright e2e passes against the production build and the live backend, and it deploys with the
compose provider (healthy services, smoke test green, no header findings, nonce-based CSP).

### Resources and prompts
Resources:
- Server and company process: `sdlc://server/info`, `sdlc://standards`, `sdlc://standards/{topic}`
  (definition-of-done, git-workflow, severity-matrix, code-review-checklist), `sdlc://playbooks` and
  `sdlc://playbooks/{name}` (new-project, new-feature, hotfix, incident, release).
- Templates: `sdlc://templates` (backend and frontend packs, template directories, stack presets) and
  `sdlc://templates/{pack}` (the files of one template directory and the variables they use).
- Per project: `sdlc://projects`, `sdlc://projects/{slug}/status | requirements | backlog | sprints |
  traceability | gates | prd | architecture | openapi | erd | threats`, `.../adr/{number}`, and the quality
  and delivery evidence: `.../tests/latest` (latest run per kind, trends, flaky candidates),
  `.../security/findings` (most severe first, with triage status), `.../environments/{env}` (configuration,
  secret names and fingerprints but never values, recent deployments) and `.../releases/{version}` (status,
  approval, artifacts, gate evidence, changelog and notes).
- A resource that cannot be read (unknown project, release, template or playbook) returns the reason.

Change events: after a state-changing tool succeeds, the server publishes `ResourceUpdated` for the
resources it changed, over `subscriptions/listen` (MCP 2026-07-28). For example `deploy`, `rollback`,
`env_up` and `config_set` update `.../environments/{env}`; `promote` updates both environments; release tools
update `.../releases/{version}`; test tools update `.../tests/latest`; scanners and `finding_triage` update
`.../security/findings`; all of them update `.../status`. A call that only asked for confirmation sends nothing.

Prompts (guided workflows that name the tools to call, in order):
- Plan and design: `getting_started`, `kickoff_interview`, `write_prd`, `write_user_stories`,
  `refine_backlog`, `plan_sprint`, `design_architecture`, `write_adr`, `design_data_model`, `design_api`,
  `design_review`.
- Build and test: `implement_story` (branch -> code -> tests -> lint -> commit -> PR), `code_review`,
  `write_tests`, `triage_defect`, `security_review`.
- Release and operate: `plan_release`, `release_readiness_review`, `incident_response`, `write_postmortem`,
  `client_handover`.

Every prompt leaves approvals, gate overrides and production changes to the user.
`tests/integration/test_resources_prompts.py` checks that each prompt names only real tools and resources.
