# SDLC Forge

An MCP server that runs the software delivery lifecycle (requirements, design, backend, frontend,
database, testing, security, CI/CD, environments, deployment, release and handover) as tools an AI
client can call. See [PLAN.md](PLAN.md) for the full design and roadmap.

**Status: Phases 0-7 done** (186 tools). Still planned: `ops`, `docs`, `handover` and `governance`
(Phase 8).

## What Phase 0 provides (foundation)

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

## What Phase 1 provides

Projects move through phases: `inception -> requirements -> design -> implementation -> testing ->
staging -> release -> maintenance`. Each step forward is checked by a **phase gate**. A failed gate leaves
the project where it is, and every decision is recorded. Overriding a gate or moving back a phase needs a
written reason.

| Toolset | Tools |
|---|---|
| `project` | `project_create` (folder, `sdlc.yaml`, README, CHANGELOG, `.gitignore`, `git init`, dev/staging/prod environments), `project_list`, `project_get`, `project_update`, `project_archive`, `project_status` (dashboard), `lifecycle_gates`, `lifecycle_advance`, `stack_presets_list` |
| `requirements` | `stakeholder_add/list/remove` (with RACI), `requirement_add/update/get/list`, `requirements_approve`, `requirement_validate` (finds ambiguous words, untestable NFRs, missing acceptance criteria, duplicates, missing NFR categories), `requirements_export` (PRD / SRS / CSV into `docs/`, with diff preview), `traceability_matrix` |
| `planning` | `epic_create/list`, `story_create/update/get/list` (Gherkin criteria, Fibonacci points, Definition of Ready and Done checks), `estimate_assist`, `task_create/update/list` (board), `sprint_create/plan/start/close/list` (capacity checks, velocity, carry-over), `risk_add/update/list`, `roadmap_generate` (Mermaid gantt + forecast) |

Gates that check things automatically today: **inception -> requirements** (vision, stakeholders, a
decision-maker, one Accountable), **requirements -> design** (functional requirements, acceptance
criteria and approval on every MUST, NFRs for performance/security/availability, validation clean) and
**design -> implementation** (see Phase 2). Later gates are reported as "not yet automated": review them by
hand and advance with an override reason until their roadmap phase lands.

## What Phase 2 provides (design)

| Toolset | Tools |
|---|---|
| `architecture` | `adr_create/update/supersede/list` (MADR files in `docs/adr/` plus an index), `component_add/remove/list` (C4: people, external systems, frontend, services, databases...), `architecture_diagram` (Mermaid context and container views), `data_model_define/list/validate/diagram`, `data_entity_remove` (entities, typed fields, relations, indexes; Mermaid ER diagram), `api_design`, `api_crud_design`, `api_endpoint_remove`, `api_list`, `api_spec_export` (OpenAPI 3.1 at `docs/api/openapi.yaml`, schemas derived from the data model), `api_validate` (API lint, plus drift against FastAPI routes in `backend/`), `nfr_checklist`, `nfr_address`, `design_review`, `architecture_document` |
| `security` | `threat_model_generate` (STRIDE threats derived from components, relations, endpoints and data fields), `threat_add/update/list` |

The **design -> implementation** gate checks: an accepted ADR; system components that each have a
technology; a data model with no validation errors; an API design with no lint errors; a threat model with
no open threat scoring 12 or more; design measures recorded for every MUST NFR; and a planned sprint for
Scrum projects.

## What Phase 3 provides (backend and database)

The backend is **generated from the design records**: the data model and the API design. Routes therefore
use the exact designed paths and operation ids, and `backend_openapi_check` proves the running app matches
the contract.

| Toolset | Tools |
|---|---|
| `backend` | `backend_scaffold`, `backend_generate`, `backend_add_resource`, `backend_add_auth`, `backend_install`, `backend_test`, `backend_run`, `backend_stop`, `backend_processes`, `backend_logs`, `backend_openapi_check` |
| `database` | `db_migration_create` (Alembic autogenerate and safety review), `db_migration_review`, `db_migration_status`, `db_migrate`, `db_downgrade`, `db_seed`, `db_query` (read-only), `db_backup`, `db_backup_list`, `db_restore` |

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
- **Auth (`backend_add_auth`):**
  - Passwords are hashed with argon2id; tokens are JWT access and refresh tokens.
  - Logins lock after repeated failures.
  - Role checks run per endpoint.
  - Password hashes are never returned; clients send `password`, which the service hashes.
- **Custom endpoints:** anything outside the CRUD pattern becomes a 501 stub in `app/api/v1/custom.py`. Later
  generations only append new stubs.
- **Tests:** pytest with factories and CRUD/auth/role tests for every designed endpoint, plus a test that the
  migrations build exactly the models' schema. They run on in-memory SQLite, or on `TEST_DATABASE_URL`.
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
and passes its own 44 tests with 94% coverage. Its live OpenAPI matches the design. Run that check with
`SDLC_SLOW_TESTS=1 pytest -k end_to_end` (about 1 minute, needs PyPI).

**Not yet:**
- **PostgreSQL:** the generated code targets it, but it hasn't been run against a live server here because
  Docker was not running. PostgreSQL backup and restore arrive in Phase 7.
- **Ownership checks:** per-record ownership checks (the IDOR mitigations from the threat model) are not
  generated. Add them in the services.
- **Many-to-many links:** these are not exposed in the API schemas yet.
- **Login lockout:** this is held in memory per process. Use Redis when running several replicas.

## What Phase 4 provides (frontend)

| Toolset | Tools |
|---|---|
| `frontend` | `frontend_scaffold`, `frontend_generate`, `frontend_add_page`, `frontend_install`, `frontend_build`, `frontend_lint`, `frontend_test`, `frontend_e2e`, `frontend_run`, `frontend_stop` |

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

**Verified:** on the Bakery sample, the generated frontend builds with no type errors, has 0 lint problems,
and passes its 22 unit tests and the Playwright e2e test in Chromium against the real API. It was also
checked by hand in a browser: registration, creating an order, and role-hidden actions. Run the whole chain
with `SDLC_SLOW_TESTS=1 pytest -k frontend_works_end_to_end` (about 90 seconds).

**Not yet:**
- Detail pages show related records by id, not by name.
- Many-to-many links can't be edited in the UI (they aren't in the API yet).
- Only the default role is exercised end to end.

## What Phase 5 provides (quality, testing, security)

Every check is recorded as evidence: test runs, scan runs, normalised findings and defects. The two testing
gates read that evidence instead of taking anyone's word for it. Re-running a scan updates its findings by
fingerprint: new problems are added and ones that are gone are marked fixed.

| Toolset | Tools |
|---|---|
| `quality` | `quality_lint` (ruff, ESLint), `quality_format`, `quality_typecheck` (mypy, tsc), `quality_complexity`, `code_review` (git diff + open findings + checklist), `precommit_install`, `standards_get`, `findings_list`, `finding_triage` |
| `testing` | `test_run` (pytest with coverage, Vitest, Playwright), `test_report` (trend, pass rate, flaky candidates), `smoke_test`, `perf_test` (built-in async load test: rps, p50/p95/p99, error rate), `defect_create/update/list`, `defect_from_test_failure`, `test_plan_generate`, `test_cases_from_story`, `uat_checklist` |
| `security` | `sast_scan` (bandit), `dependency_audit` (pip-audit, npm audit), `secret_scan` (built in; matched values are never returned), `sbom_generate` (CycloneDX 1.5), `security_headers_check`, `container_scan` (trivy when installed), plus the Phase 2 threat-model tools |

**Gates now automated:**
- **implementation -> testing:**
  - every MUST story and every story in an active sprint is done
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

**Not yet:**
- **DAST:** an OWASP ZAP scan needs Docker (Phase 7).
- **Frontend SAST:** the frontend has ESLint and a strict CSP, but no dedicated security plugin.
- **Container scanning:** needs trivy installed.
- **Load testing:** the load test runs from one machine. Use it against staging for realistic numbers.

## What Phase 6 provides (version control, CI/CD, containers)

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
  `production` environment. The actual deploy step arrives with Phase 7's providers.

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
- **Helm templates** aren't rendered because helm isn't installed.
- **PostgreSQL:** the CI's backend tests against PostgreSQL first run in CI.
- **GitHub CLI:** `pr_create` and `pr_status` need `gh`.

## What Phase 7 provides (environments, deploy, release)

| Toolset | Tools |
|---|---|
| `environments` | `env_create`, `env_list`, `config_set`, `config_diff`, `feature_flag_set`, `secret_set`, `secret_generate`, `secrets_bootstrap`, `secret_list`, `secret_rotate`, `secret_delete`, `env_up`, `env_down`, `env_health`, `env_logs`, `db_backup_env`, `db_restore_env` |
| `deploy` | `deploy`, `promote`, `rollback`, `deploy_history` |
| `release` | `version_bump`, `release_create`, `release_candidate`, `release_approve`, `release_notes`, `release_publish`, `release_yank`, `hotfix_start`, `release_list` |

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
- **release -> maintenance:** checks that the release is live and healthy in prod. Handover and monitoring
  come in Phase 8.

**Verified on Docker:**
- **Real deploys:** a staging deploy (Postgres, migrations, backend, nginx frontend, all healthy, smoke test
  passing) and a release published to prod running the identical image that staging tested.
- **Safety rules:** promoting before approval was refused. A deliberately broken version was rolled back
  automatically. pg_dump backup and restore worked.
- **Secrets:** stayed out of the audit log.
- **Gates:** the staging -> release gate passed on that evidence.
- **Repeatable:** run it with `SDLC_SLOW_TESTS=1 pytest -k deploy_release_and_rollback` (about 4 minutes,
  Docker required).

**Not yet:**
- **Deploy strategies:** the compose provider recreates containers, with a few seconds of downtime. Blue-green
  and canary need a load balancer (Kubernetes/Helm provider, Phase 9).
- **Other providers:** `ssh-vm` and `k8s` deploys aren't implemented.
- **DAST:** the OWASP ZAP scan isn't wired in yet.

### Resources and prompts
Resources: `sdlc://server/info`, `sdlc://standards`, `sdlc://standards/{topic}` (definition-of-done,
git-workflow, severity-matrix, code-review-checklist), `sdlc://projects`, and per project
`sdlc://projects/{slug}/status | requirements | backlog | sprints | traceability | gates | prd |
architecture | openapi | erd | threats`, and `sdlc://projects/{slug}/adr/{number}`.

Prompts: `getting_started`, `kickoff_interview`, `write_prd`, `write_user_stories`, `plan_sprint`,
`design_architecture`, `write_adr`, `design_data_model`, `design_api`, `design_review`.

## Setup

```powershell
cd D:\My_reaL_PROJECTS\sdlc-mcp-server
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
.venv\Scripts\sdlc-forge doctor --config sdlc-forge.toml
```

### Register with an MCP client (stdio)

```powershell
<mcp-client> add sdlc-forge -- D:\My_reaL_PROJECTS\sdlc-mcp-server\.venv\Scripts\sdlc-forge.exe serve --config D:\My_reaL_PROJECTS\sdlc-mcp-server\sdlc-forge.toml
```

### JSON client configuration

```json
{
  "mcpServers": {
    "sdlc-forge": {
      "command": "D:\\My_reaL_PROJECTS\\sdlc-mcp-server\\.venv\\Scripts\\sdlc-forge.exe",
      "args": ["serve", "--config", "D:\\My_reaL_PROJECTS\\sdlc-mcp-server\\sdlc-forge.toml"]
    }
  }
}
```

### HTTP transport

```powershell
$env:SDLC_HTTP_TOKEN = "<a long random string>"
.venv\Scripts\sdlc-forge serve --config sdlc-forge.toml --transport streamable-http
```
The endpoint is `http://127.0.0.1:8765/mcp`, and every request needs `Authorization: Bearer <token>`.

## Development

```powershell
.venv\Scripts\python -m pytest
.venv\Scripts\ruff check src tests
.venv\Scripts\mypy
```
