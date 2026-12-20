# SDLC Forge — an MCP server for the whole software delivery lifecycle

> **This is the original design document and build roadmap, kept for history.** Everything in it has been
> built. For what the server is and how to use it, see the [README](../README.md); for the current details,
> see [reference.md](reference.md) and [tools.md](tools.md). Where this document differs, those are right.

**Status:** Plan v0.1 (2026-11-29), implemented through Phase 9; updated 2026-12-12. This is the original design: where the shipped server differs, the README and `toolsets_list` are the reference.
**Goal:** One MCP server that any MCP client (an AI agent or assistant) can use to take an application from idea to a release that clients or users can run, using the processes a typical software company follows: requirements, design, backend, frontend, database (SQLAlchemy + Alembic), testing, security, CI/CD, environments, deployment, release, handover, and operations.

"Fully working" here means: starting from an empty folder, an agent can use **only this server's tools** to produce a running, tested, containerized, versioned app with docs, deploy it to a local **staging** and **production-like** environment, and package it for the client. Cloud deployment (AWS/Azure/GCP/Kubernetes) uses the same interface through pluggable providers and needs the user's own credentials.

---

## 1. Design principles

1. **The server holds process state and does real work.** It does not just return advice. It tracks the project's lifecycle in its own database, writes real files from tested templates, and runs real tools (pytest, ruff, alembic, docker, git) in a sandbox.
2. **Phase gates, like a real company.** Each SDLC phase has entry and exit criteria (for example: no release without passing tests, a security scan, and a changelog). The server enforces them, and a human can override them with a recorded reason.
3. **Deterministic first, AI second.** Scaffolding, migrations, CI files, and Dockerfiles come from versioned Jinja2 templates that are known to work. The AI client fills in the parts that need judgment (domain models, business logic, UI), and MCP **prompts** guide it.
4. **Safe by default.** All file access stays inside the configured workspace. Shell commands go through an allowlist. Anything destructive or outward-facing (prod deploy, `git push`, DB downgrade, dropping data) needs explicit confirmation through a token or elicitation. Secrets are never returned in tool output.
5. **Traceable.** Every tool call that changes something is written to an audit log. Requirements link to stories, stories to tasks, tasks to commits, tests, and releases. This is the traceability matrix a client audit asks for.
6. **Stack-pluggable.** The defaults are FastAPI + SQLAlchemy 2.0 + Alembic + PostgreSQL + React (Vite + TypeScript). Stacks are template packs behind one interface, so Django, Next.js, Express, or other stacks can be added later without changing the tools.

---

## 2. Technology choices for the server itself

| Concern | Choice | Why |
|---|---|---|
| Language | Python 3.11+ (3.11.9 is installed) | First-class MCP SDK. SQLAlchemy is native. Matches the default generated backend. |
| MCP framework | Official `mcp` Python SDK (`FastMCP`) | Tools, resources, prompts, progress, elicitation; stdio and Streamable HTTP transports |
| Server state DB | SQLite (default) or PostgreSQL via SQLAlchemy 2.0 ORM + Alembic | The server uses the same stack it generates ("dogfooding") |
| Validation | Pydantic v2 | Typed tool inputs and outputs, and JSON Schema for MCP |
| Templates | Jinja2 + a manifest per template pack | Deterministic, testable scaffolding |
| Process runner | `asyncio.create_subprocess_exec` + allowlist + timeouts + output caps | Runs tests, linters, docker, and git safely |
| Git | `git` CLI through the runner (GitPython optional) | Works the same on Windows, Linux, and macOS |
| Containers | Docker Engine / Docker Compose v2 CLI (Docker 29.5 is installed) | Local staging and prod-like environments |
| Packaging | `pyproject.toml` (hatchling), installable with `pip`/`pipx`/`uvx` | `sdlc-forge` console entry point |
| Server tests | pytest, pytest-asyncio, MCP in-memory client sessions, golden-file template tests | |
| Lint/type | ruff, mypy (strict on `core/`) | |

Toolchain the generated apps need on the host: Python 3.11+, Node 22 (installed), Docker (installed), git (installed). `uv` is optional; the server uses it if found and falls back to `pip`/`venv`.

---

## 3. Architecture

```
┌──────────────────────────── MCP client (e.g. a desktop AI app) ────────────────────────────┐
│  tools/call · resources/read · prompts/get · progress notifications · elicitation         │
└───────────────────────────────────────────┬────────────────────────────────────────────────┘
                                            │ stdio  |  Streamable HTTP (+ bearer auth)
┌───────────────────────────────────────────▼────────────────────────────────────────────────┐
│ sdlc_forge.server  (FastMCP app, registers modules)                                         │
│ ┌───────────── Tool modules (one per SDLC domain) ──────────────┐  ┌── Resources ──┐ ┌Prompts┐│
│ │ project · requirements · planning · architecture · backend   │  │ sdlc://...    │ │ PRD,  ││
│ │ frontend · database · quality · testing · security · vcs     │  │ standards,    │ │ ADR,  ││
│ │ cicd · containers · environments · deploy · release · ops    │  │ templates,    │ │ review││
│ │ docs · handover · governance                                  │  │ project state │ │ ...   ││
│ └───────────────────────────────┬───────────────────────────────┘  └───────────────┘ └──────┘│
│ ┌─────────────────────────────── Core services ─────────────────────────────────────────────┐│
│ │ Workspace (path jail) · Runner (allowlist, timeouts) · TemplateEngine · GateEngine        ││
│ │ StateStore (SQLAlchemy) · AuditLog · SecretsVault · ConfirmationService · ProviderRegistry││
│ └───────────────────────────────────────────────────────────────────────────────────────────┘│
└────────────────────────────┬──────────────────────────┬────────────────────────┬────────────┘
                             │                          │                        │
                    Workspace files           Host tools (git, docker,     Deploy providers
                 (generated projects)          python, node, pytest…)    (compose, k8s, cloud)
```

### 3.1 Core services

- **Workspace.** Each project lives under `SDLC_WORKSPACE_ROOT/<slug>/`. Every path is resolved and checked with `is_relative_to(root)`. Symlinks that point outside the root are rejected. Files are written atomically (temp file, then rename). Writes are diffable: a tool can return a unified diff instead of writing when `dry_run=true`.
- **Runner.** Takes argv lists only, never `shell=True`. Commands are checked against an allowlist (`python, pip, uv, pytest, ruff, mypy, alembic, node, npm, npx, git, docker, kubectl, helm, gitleaks, trivy, bandit, pip-audit, semgrep`) with per-command subcommand rules (for example, `git push` and `docker system prune` need confirmation). Other controls: cwd pinned inside the workspace, environment scrubbed except for an allowlist, timeouts, output truncated to N KB with the full log saved as an artifact, streaming progress through `ctx.report_progress`, and process-tree kill on cancel (Windows Job Objects / POSIX process groups).
- **TemplateEngine.** Template packs (`templates/<pack>/manifest.yaml` with variables, files, post-gen hooks). Rendering is a pure function from variables to a file map, so it is golden-testable. Merging into existing files uses region markers (`# sdlc-forge:begin <id>` … `# sdlc-forge:end`) so regeneration never overwrites hand-written code.
- **StateStore.** SQLAlchemy 2.0 models (see §5) with Alembic migrations shipped in the package. Migrations run automatically on startup.
- **GateEngine.** Declarative gate rules per phase transition (YAML, overridable per project). It evaluates checks such as "coverage ≥ 80%", "0 critical vulns", "all P1 stories done", "changelog entry exists", and "staging smoke test passed in the last 24h", and returns pass/fail plus evidence.
- **AuditLog.** An append-only table: who/what/when/tool/args (with secrets redacted)/result hash. It can be exported as JSONL.
- **SecretsVault.** Per-environment secrets, encrypted at rest with Fernet. The key comes from the OS keyring, or from an `SDLC_MASTER_KEY` env var as a fallback. Tools return only names and fingerprints, never values. Secrets are injected into `.env` files that are gitignored, or into docker/k8s secrets.
- **ConfirmationService.** For dangerous operations, the first call returns a plan and a short-lived `confirm_token`, and the second call with the token executes. If the client supports MCP elicitation, the server asks the user directly instead.
- **ProviderRegistry.** Plugin interfaces: `DeployProvider` (compose, k8s, aws-ecs, azure-container-apps, gcp-cloud-run, ssh-vm), `VcsHostProvider` (GitHub through `gh`/REST, GitLab, Azure DevOps), `IssueTrackerProvider` (internal default, Jira, GitHub Issues), and `NotifierProvider` (Slack/Teams webhooks, email).

---

## 4. Repository layout

```
sdlc-mcp-server/
├─ pyproject.toml
├─ README.md
├─ PLAN.md                         ← this document
├─ alembic.ini
├─ src/sdlc_forge/
│  ├─ __main__.py                  # `python -m sdlc_forge` / `sdlc-forge` CLI (serve, doctor, migrate)
│  ├─ server.py                    # FastMCP app factory, module registration, lifespan
│  ├─ config.py                    # pydantic-settings: workspace root, db url, transports, policy
│  ├─ core/
│  │  ├─ workspace.py  runner.py  templates.py  gates.py  audit.py
│  │  ├─ secrets.py    confirm.py providers.py  errors.py  ids.py
│  ├─ db/
│  │  ├─ base.py  session.py  models/ (one file per aggregate)
│  │  └─ migrations/ (alembic env + versions)
│  ├─ tools/                       # one module per SDLC domain, see §6
│  │  ├─ project.py requirements.py planning.py architecture.py
│  │  ├─ backend.py frontend.py database.py
│  │  ├─ quality.py testing.py security.py vcs.py
│  │  ├─ cicd.py containers.py environments.py deploy.py release.py
│  │  ├─ ops.py docs.py handover.py governance.py
│  ├─ resources/                   # sdlc:// resource handlers
│  ├─ prompts/                     # MCP prompt definitions + markdown bodies
│  ├─ providers/                   # deploy/vcs/tracker/notifier implementations
│  ├─ policies/                    # default gate rules, command allowlist, standards
│  └─ templates/                   # template packs
│     ├─ backend-fastapi/  frontend-react-vite/  db-postgres/
│     ├─ ci-github-actions/  ci-gitlab/  docker/  k8s-helm/
│     ├─ docs/ (PRD, SRS, ADR, runbook, user manual, release notes)
│     └─ monorepo-root/ (Makefile/justfile, pre-commit, editorconfig, README)
└─ tests/
   ├─ unit/  integration/  golden/  e2e/   # e2e = full idea→release run
```

---

## 5. Data model (server state, SQLAlchemy 2.0)

Every entity has `id (ULID)`, `project_id`, `created_at`, `updated_at`, and `created_by`.

| Entity | Key fields | Notes |
|---|---|---|
| **Project** | slug, name, description, stack (json), phase, repo_path, methodology (scrum/kanban/waterfall), version | Phase is an enum: `inception → requirements → design → implementation → testing → staging → release → maintenance` |
| **Stakeholder** | name, role (client, PO, dev, QA, ops), contact | RACI |
| **Requirement** | key (REQ-001), type (functional/non-functional/constraint), title, description, priority (MoSCoW), status, acceptance_criteria (json) | NFR subtypes: perf, security, availability, a11y, compliance |
| **Epic / UserStory** | key, title, "as a / I want / so that", acceptance criteria (Gherkin), story_points, status, requirement_ids | |
| **Task** | key, story_id, type (feature/bug/chore/spike), assignee, status, branch, estimate | |
| **Sprint / Milestone** | name, goal, start, end, capacity, status | velocity is computed |
| **Risk** | description, probability, impact, mitigation, owner, status | risk register |
| **ArchitectureDecision (ADR)** | number, title, context, decision, consequences, status (proposed/accepted/superseded) | |
| **Component** | name, kind (service/frontend/db/queue/cache), tech, interfaces (json) | C4 model, level 2 |
| **ApiEndpoint** | method, path, request/response schema, auth, component_id | Kept in sync with the OpenAPI spec |
| **DataEntity** | name, fields (json: name, type, nullable, unique, default, fk), indexes, relations | Source for SQLAlchemy model generation |
| **Migration** | revision, message, applied_envs (json) | Mirrors Alembic |
| **TestRun** | kind (unit/integration/e2e/perf/a11y), tool, passed, failed, skipped, coverage, duration, report_path, commit_sha | |
| **Defect** | key, severity (S1–S4), priority, steps, expected/actual, status, found_in_version, fixed_in_version, linked_test | |
| **QualityReport / SecurityFinding** | tool, rule, severity, file, line, status (open/accepted/fixed), cve | |
| **Environment** | name (dev/test/staging/prod/…), provider, url, config (json), protected (bool), promotion_order | |
| **Secret** | env_id, name, ciphertext, fingerprint, rotated_at | Values are never returned |
| **Build / Artifact** | commit_sha, version, images (json: name, digest), sbom_path, signed | |
| **Deployment** | env_id, artifact_id, status, strategy (recreate/rolling/blue-green/canary), started/finished, health, rollback_of | |
| **Release** | version (SemVer), status (draft/rc/released/yanked), changelog, notes_path, git_tag, approved_by, gate_results | |
| **Incident** | severity, title, timeline (json), root_cause, actions, status, postmortem_path | |
| **GateEvaluation** | transition, rule results (json), passed, overridden_by, reason | |
| **AuditEvent** | tool, args_redacted, outcome, duration, actor | append-only |

---

## 6. Tool catalog (the core of the server)

Shipped names differ in places (e.g. `threat_model` became `threat_model_generate`, `complexity_report` became `quality_complexity`, `lint`/`format`/`typecheck` are `quality_lint`/`quality_format`/`quality_typecheck`, `audit_log` became `audit_query`, `tracker_sync` became the `tracker_*` tools); notes in *italics* record what was built.

Naming: `<domain>_<verb>`. Every tool has typed Pydantic input/output, supports `project` (slug) where relevant, and mutating tools accept `dry_run`. Tools marked ⚠ need confirmation. Tools marked ⚙ run host processes.

### 6.1 Project & lifecycle (`project`)
- `project_create(name, description, methodology, stack_preset?)` creates the workspace folder, git init, state row, and default environments (dev, staging, prod).
- `project_list()`, `project_get(project)`, `project_archive(project)` ⚠
- `project_status(project)` returns a dashboard: phase, open stories, test health, last deploy per env, blockers.
- `lifecycle_advance(project, to_phase, override_reason?)` runs the GateEngine for the transition. It fails with evidence, or advances.
- `lifecycle_gates(project, transition?)` shows the rules and their current evaluation.
- `stack_presets_list()` lists the available template packs and their variables.
- `doctor()` ⚙ checks host prerequisites (python, node, docker, git, optional gh/kubectl/trivy) and versions.

### 6.2 Requirements engineering (`requirements`)
- `stakeholder_add / list`
- `requirement_add(type, title, description, priority, acceptance_criteria[])`, `requirement_update`, `requirement_list(filter)`, `requirement_get`
- `requirement_validate(project)` lints requirements: ambiguity words ("fast", "user-friendly"), missing acceptance criteria, untestable NFRs, duplicates.
- `requirements_export(format=srs|prd|csv)` renders an SRS/PRD document from templates into `docs/`.
- `traceability_matrix(project)` maps requirement → stories → tasks → tests → release, and flags gaps.

### 6.3 Planning & project management (`planning`)
- `epic_create`, `story_create(epic, as_a, i_want, so_that, gherkin_criteria, points)`, `story_update`, `story_list`
- `task_create`, `task_update(status, assignee)`, `task_list(board view)`
- `sprint_create(goal, start, end, capacity)`, `sprint_plan(sprint, story_ids)` checks capacity, `sprint_close` computes velocity and moves leftovers.
- `estimate_assist(story)` returns heuristics and historical velocity (the AI client makes the final call).
- `risk_add / list / update`
- `roadmap_generate(project)` builds a milestone timeline as Markdown + Mermaid gantt.
- `tracker_sync(provider=github|jira)` is an optional two-way sync with an external tracker. *(Built in Phase 9 as the `tracker` toolset: `tracker_link`, `tracker_push`, `tracker_pull`, `tracker_status`, `tracker_comments`; GitHub Issues via `gh` and a self-hosted Gitea via its REST API; Gitea was chosen over Jira because it is open source and needs no account.)*

### 6.4 Architecture & design (`architecture`)
- `adr_create(title, context, decision, consequences)`, `adr_list`, `adr_supersede`, which write `docs/adr/NNNN-*.md`.
- `component_add / list`, `architecture_diagram(level=context|container|component)` generates C4 views as Mermaid/PlantUML from the component table.
- `api_design(endpoints[])` stores the design and generates/updates `openapi.yaml`.
- `api_validate()` ⚙ lints the OpenAPI spec and diffs it against the implemented FastAPI routes (contract drift).
- `data_model_define(entities[])` stores DataEntity definitions (the single source for DB generation) and renders an ER diagram (Mermaid `erDiagram`).
- `nfr_checklist(project)` maps NFRs to concrete design measures (caching, rate limits, indexes, HA).
- `design_review(project)` returns a structured checklist plus the gaps it found (paired with the `design_review` prompt).

### 6.5 Backend (`backend`) — default: FastAPI + SQLAlchemy 2.0 (async) + Pydantic v2
- `backend_scaffold(project, options{auth: jwt|oauth2|none, async_db, celery, redis})` generates:
  - `backend/app/{main.py, core/config.py (pydantic-settings), core/security.py, db/session.py, db/base.py, models/, schemas/, repositories/, services/, api/v1/routers/, deps.py}`
  - structured logging (structlog/JSON), request-id middleware, CORS, error handlers, `/healthz` and `/readyz`, Prometheus `/metrics`
  - `pyproject.toml` with ruff/mypy/pytest config, plus `tests/conftest.py` with a transactional test DB fixture
- `backend_add_resource(entity, operations=[list,get,create,update,delete], auth_required)` generates model, schema, repository, service, router, and tests for one entity, in a layered architecture, from the DataEntity definition.
- `backend_add_endpoint(method, path, request_schema, response_schema, service_fn)` adds a custom endpoint stub plus a test stub, inside region markers.
- `backend_add_auth(strategy)` adds users/roles models, password hashing (argon2), JWT access/refresh, RBAC dependency, and auth tests.
- `backend_add_background_jobs(engine=celery|arq)`, `backend_add_cache(redis)`, `backend_add_email(provider)`, `backend_add_file_storage(local|s3)` *(Built 2026-12-12 for FastAPI (ARQ), Django (Celery) and Express (BullMQ): Redis-backed with in-process fallbacks, SMTP email, local or S3 storage, each with generated tests; compose gets redis and worker services.)*
- `backend_run(project, env=dev)` ⚙ starts uvicorn in the background and returns a process handle; `backend_stop(handle)`.
- `backend_openapi_export()` ⚙ dumps the live OpenAPI spec for the frontend client generator.

### 6.6 Frontend (`frontend`) — default: React 18 + Vite + TypeScript
- `frontend_scaffold(project, options{ui: tailwind|mui, state: tanstack-query+zustand, router: react-router, i18n, auth})` generates the app shell, layout, routing, auth context, API client wrapper, error boundary, env handling (`VITE_*`), ESLint + Prettier, Vitest + Testing Library, Playwright config.
- `frontend_generate_api_client()` ⚙ generates a typed client from `openapi.yaml` (`openapi-typescript` / `orval`), so the frontend and backend stay in sync.
- `frontend_add_page(name, route, kind=list|detail|form|dashboard, entity?)` generates a CRUD page wired to the generated client, with loading, empty, and error states and a test.
- `frontend_add_component(name, props)`, `frontend_add_form(entity)` (react-hook-form + zod from the schema) *(Built 2026-12-12 for React + Vite and Next.js; `frontend_add_form` also takes `operation=create|update`.)*
- `frontend_run(project)` ⚙, `frontend_build(project)` ⚙
- `frontend_a11y_check(url)` ⚙ runs axe through Playwright and stores findings.

### 6.7 Database (`database`) — SQLAlchemy 2.0 + Alembic, PostgreSQL default, SQLite for tests
- `db_scaffold(engine=postgresql|mysql|sqlite)` sets up Alembic (`alembic.ini`, async `env.py`, naming conventions for constraints) and the compose service for the DB.
- `db_model_generate(entities?)` renders SQLAlchemy 2.0 typed models (`Mapped[]`, `mapped_column`) from DataEntity definitions: relationships, indexes, constraints, soft-delete/timestamp mixins.
- `db_migration_create(message, autogenerate=true)` ⚙ runs `alembic revision --autogenerate`. The server then **reviews the generated script** for dangerous operations (drop column/table, type narrowing, NOT NULL without default) and flags them.
- `db_migrate(env, target=head)` ⚙ (⚠ for protected envs) and `db_downgrade(env, target)` ⚠ ⚙
- `db_migration_status(env)` ⚙ shows the current revision vs head for each environment.
- `db_seed(env, dataset=demo|fixtures)` ⚙ generates and loads seed data (Faker-based factories).
- `db_backup(env)` ⚙ / `db_restore(env, backup_id)` ⚠ ⚙ use pg_dump/pg_restore inside the DB container.
- `db_query(env, sql, read_only=true)` ⚙ runs read-only queries in a transaction that is rolled back. Writes need ⚠, and prod is blocked by default.
- `db_schema_diff(env_a, env_b)` ⚙ detects drift between environments. *(Built: tables, columns, types, nullability and indexes, read from the catalogue of PostgreSQL or SQLite.)*
- `db_index_advisor(env)` ⚙ runs EXPLAIN on recorded slow queries and suggests indexes. *(Built: unindexed foreign keys, sequential-scan-heavy tables from pg_stat, and EXPLAIN of the queries passed in; it never changes the database.)*

### 6.8 Code quality & standards (`quality`)
- `standards_get(language)` serves the coding standards resource (naming, layering, error handling, logging).
- `lint(project, scope=backend|frontend|all, fix=false)` ⚙ runs ruff / eslint and stores findings.
- `format(project)` ⚙ runs ruff format / prettier.
- `typecheck(project)` ⚙ runs mypy / tsc.
- `complexity_report(project)` ⚙ runs radon / eslint complexity, and finds duplication.
- `precommit_install(project)` ⚙ sets up the pre-commit config (ruff, eslint, gitleaks, commitlint).
- `code_review(diff_ref)` returns a structured review payload (diff + standards + checklist) for the AI client to review, and stores the review outcome.

### 6.9 Testing & QA (`testing`)
- `test_plan_generate(project)` builds a test plan from requirements and stories: scope, levels, environments, entry/exit criteria.
- `test_cases_from_story(story)` turns Gherkin criteria into test case records and test stubs (pytest-bdd / Playwright).
- `test_run(project, kind=unit|integration|e2e|all, coverage=true)` ⚙ runs pytest/vitest/playwright, parses JUnit XML and coverage, stores a TestRun, and links failures to stories.
- `test_report(project, run_id?)` covers trends, flaky tests (fail→pass on retry), and coverage per module.
- `perf_test(env, scenario, users, duration)` ⚙ generates and runs a k6 or Locust script and stores p50/p95/p99 and error rate.
- `smoke_test(env)` ⚙ checks health endpoints, a login flow, and key pages. Promotion gates use it.
- `defect_create / update / list`, `defect_from_test_failure(run_id, test)`
- `uat_checklist(release)` generates the client UAT script and sign-off sheet.

### 6.10 Security (`security`) — DevSecOps
- `threat_model(project)` runs STRIDE over components/endpoints and returns a threat list linked to Risk rows.
- `sast_scan()` ⚙ runs the backend pack's SAST tool (bandit, or eslint-plugin-security for Node) and eslint-plugin-security over the frontend (`eslint.security.mjs`).
- `dependency_audit()` ⚙ runs pip-audit + npm audit, normalized with CVE/severity.
- `secret_scan()` ⚙ runs gitleaks over the repo and history.
- `container_scan(image)` ⚙ runs trivy.
- `sbom_generate(artifact)` ⚙ produces CycloneDX for the Python and npm deps and the images.
- `dast_scan(env)` ⚙ runs an OWASP ZAP baseline against staging (via docker).
- `security_findings_list / triage(finding, status=accepted|false_positive, reason)`
- `security_headers_check(url)` checks CSP, HSTS, X-Frame-Options, cookie flags.
- `owasp_asvs_checklist(level)` maps the checklist to the project's evidence.

### 6.11 Version control & collaboration (`vcs`)
- `git_init / status / diff / log` ⚙
- `branch_create(task)` ⚙ creates branches per the configured strategy (GitHub Flow / GitFlow / trunk-based): `feature/TASK-12-slug`.
- `commit(message, paths?)` ⚙ enforces Conventional Commits and links the task key.
- `git_push(remote, branch)` ⚠ ⚙, `remote_add(url)` ⚙
- `pr_create(title, body, base)` ⚠ ⚙ (via a `VcsHostProvider`, e.g. `gh`). The PR body is generated from linked stories and test results.
- `pr_status / pr_merge` ⚠
- `codeowners_generate()`, `branch_protection_recommendations()`

### 6.12 CI/CD (`cicd`)
- `ci_generate(provider=github-actions|gitlab|azure-pipelines)` writes pipelines: lint → typecheck → unit tests (with a Postgres service) → build → security scans → image build/push → deploy staging → smoke → manual approval → deploy prod. Matrix builds, caching, and artifacts are included.
- `ci_validate()` ⚙ runs actionlint or schema validation.
- `ci_run_local(job)` ⚙ runs the same pipeline stages locally through the Runner. This is the "pipeline-as-tools" mode, so the full flow works with no CI host.
- `ci_status(provider)` reads remote pipeline status when a VCS host is configured.
- `cd_strategy_set(env, strategy=recreate|rolling|blue-green|canary)`

### 6.13 Containers & build (`containers`)
- `dockerfile_generate(component)` creates multi-stage, non-root, slim/distroless images, healthcheck, `.dockerignore`.
- `compose_generate(envs)` writes `compose.yaml` + `compose.<env>.yaml` overrides (db, redis, backend, frontend via nginx, reverse proxy, optional observability stack).
- `image_build(component, version)` ⚙ builds with labels (OCI: version, revision, source) and records the digest in Build/Artifact.
- `image_push(registry)` ⚠ ⚙
- `k8s_manifests_generate(chart=helm)` creates Deployment, Service, Ingress, HPA, ConfigMap, Secret refs, probes, resource limits, PodDisruptionBudget, NetworkPolicy.

### 6.14 Environments & configuration (`environments`)
- `env_create(name, provider, url, protected, promotion_order)`, `env_list`, `env_get`
- `config_set(env, key, value)` / `config_get` / `config_diff(env_a, env_b)` for non-secret config (12-factor).
- `secret_set(env, name, value)` (write-only), `secret_list(env)` (names + fingerprints), `secret_rotate(env, name)` ⚠
- `env_render(env)` writes the `.env.<env>` / compose env / k8s Secret manifests. Secrets go only into gitignored files.
- `env_up(env)` ⚙ / `env_down(env)` ⚠ ⚙ bring a whole environment up or down (compose project `<slug>-<env>`, isolated ports/networks/volumes).
- `env_health(env)` ⚙ checks containers, health endpoints, DB migration level, and versions deployed.
- `feature_flag_set(env, flag, value)` uses a simple flag table + SDK in the generated backend.

### 6.15 Deployment (`deploy`)
- `deploy(env, version|artifact, strategy?)` ⚙ (⚠ for protected envs). Pipeline: gate check → pull/build images → run DB migrations (with a pre-deploy backup on protected envs) → roll out with the strategy → health check → smoke test → mark the Deployment healthy, or **auto-rollback**.
- `deploy_status(env)`, `deploy_history(env)`
- `promote(from_env, to_env)` ⚠ promotes the exact same artifact digest (build once, deploy many).
- `rollback(env, to_deployment?)` ⚠ ⚙ (the DB rollback policy is explicit, because a schema downgrade is not automatic)
- Providers: `compose` (fully working locally), `ssh-vm` (compose over SSH), `k8s` (kubectl/helm), and `aws-ecs` / `azure-aca` / `gcp-cloudrun` (through their CLIs, once credentials exist).
- Strategies *(built in Phase 9)*: blue-green on compose/ssh-vm (nginx edge proxy, two colors, the old color kept for an instant rollback) and on k8s (two Deployments, Service selector switch); canary on k8s (replica-weighted, promoted after a pod-level 5xx/restart analysis, otherwise aborted) and on compose/ssh-vm (the idle color takes a share of the traffic at the edge, judged by its own metrics); `env_k8s_configure renderer=helm` deploys the generated chart with `helm upgrade --install` and rolls back with `helm rollback`.

### 6.16 Release management (`release`)
- `version_bump(kind=major|minor|patch|auto)` works out the next version from Conventional Commits and updates `pyproject.toml`, `package.json`, and `VERSION`.
- `changelog_generate(from, to)` writes Keep-a-Changelog format from commits + stories + fixed defects.
- `release_create(version)` drafts a Release row with gate evaluation (tests green, 0 critical findings, migrations reviewed, staging smoke passed, UAT signed off).
- `release_candidate(version)` ⚙ builds, tags `vX.Y.Z-rc.N`, and deploys to staging.
- `release_approve(version, approver, notes)` records the sign-off (CAB-style).
- `release_publish(version)` ⚠ ⚙ creates the git tag, release notes, artifacts (images, SBOM, checksums), the GitHub Release if configured, and deploys to prod.
- `release_notes(version, audience=client|internal)` writes user-facing notes in plain language, or technical notes.
- `hotfix_start(base_version)` / `hotfix_finish()` cover the hotfix branch flow. *(Built: `hotfix_finish(version)` merges the tagged hotfix branch into main and deletes it, or reports conflicts without changing anything.)*
- `release_yank(version, reason)` ⚠

### 6.17 Operations & maintenance (`ops`)
- `observability_setup(stack=prometheus-grafana-loki|otel)` adds compose services, dashboards (RED metrics), alert rules, and OpenTelemetry tracing in the backend.
- `logs(env, service, since, grep)` ⚙ returns capped log output.
- `metrics_snapshot(env)` ⚙ returns key SLIs (latency, error rate, saturation).
- `slo_define(service, objective, window)` / `slo_report`
- `incident_open / update / resolve`, `postmortem_generate(incident)` (blameless template)
- `backup_schedule(env, cron)` writes a backup job manifest. `dr_drill(env)` ⚙ restores the latest backup into a scratch environment and verifies it.
- *(Phase 9)* Off-site copies to any S3-compatible target (`offsite_configure`, default a managed MinIO, rclone client, retention by age; `dr_drill source=offsite`), blackbox uptime probes of every environment with an alert and dashboard panels, and the monitoring stack next to ssh-vm (remote compose + ssh tunnel) and k8s (in-namespace Deployments + port-forwards) environments; scheduled backups on ssh-vm (a sidecar on the host) and k8s/knative (a CronJob to a PVC).
- `dependency_update_check()` ⚙ lists outdated packages and generates a Renovate/Dependabot config.
- `maintenance_report(project)` combines tech debt, outdated deps, open defects, and SLO burn.

### 6.18 Documentation (`docs`)
- `docs_generate(kind=readme|architecture|api|runbook|user_manual|onboarding|contributing|security_policy)` renders from state + templates.
- `docs_site_build()` ⚙ builds an MkDocs Material site from `docs/`.
- `api_docs_publish()` exports the OpenAPI spec plus Redoc static HTML.

### 6.19 Client handover (`handover`)
- `handover_package(version)` ⚙ produces a zip/folder with: release notes, user manual, admin/runbook, deployment guide (compose + k8s), environment and secret checklist (names only), API docs, architecture docs, test summary + coverage, security scan summary + SBOM, license report, known issues, support/SLA contacts, and UAT sign-off.
- `license_report()` ⚙ shows the third-party licenses of all deps and flags copyleft.
- `training_material(audience)` writes a walkthrough outline / quick-start guide.

### 6.20 Governance (`governance`)
- `audit_log(project, filter)`, `audit_export(format=jsonl|csv)`
- `policy_get / policy_set(gate rules, allowlist, protected envs)` ⚠
- `compliance_checklist(framework=gdpr|soc2-lite|iso27001-lite)` maps controls to evidence the server already has (audit log, scans, access, backups).

**Size:** about 150 tools. Many MCP clients behave poorly with that many. Mitigation: **toolsets**. The server starts with `SDLC_TOOLSETS=core,requirements,…` (default: everything except ops/governance), and a meta-tool `toolsets_enable(names[])` sends `notifications/tools/list_changed`, so clients see only what the current phase needs.

---

## 7. MCP resources

| URI | Content |
|---|---|
| `sdlc://projects` | project list |
| `sdlc://projects/{slug}/status` | lifecycle dashboard (JSON + Markdown) |
| `sdlc://projects/{slug}/requirements` · `/stories` · `/backlog` · `/sprints/{id}` | planning data |
| `sdlc://projects/{slug}/architecture` · `/adr/{n}` · `/openapi` · `/erd` | design artifacts |
| `sdlc://projects/{slug}/tests/latest` · `/security/findings` · `/traceability` | quality evidence |
| `sdlc://projects/{slug}/environments/{env}` | env config (no secrets), current deployment, health |
| `sdlc://projects/{slug}/releases/{version}` | release record + notes + gate evidence |
| `sdlc://standards/{topic}` | coding standards, git workflow, review checklist, DoR/DoD, severity matrix |
| `sdlc://templates` · `sdlc://templates/{pack}` | template catalog + variables |
| `sdlc://playbooks/{name}` | step-by-step playbooks (new project, new feature, hotfix, incident, release) |

Resources support subscriptions where it helps (for example, deployment status changes).

## 8. MCP prompts (guided workflows for the AI client)

`kickoff_interview` (elicit vision, users, scope, constraints) · `write_prd` · `refine_backlog` · `write_user_stories` · `design_architecture` · `write_adr` · `design_data_model` · `design_api` · `implement_story` (branch → code → tests → lint → commit → PR) · `code_review` · `write_tests` · `triage_defect` · `security_review` · `plan_release` · `release_readiness_review` · `incident_response` · `write_postmortem` · `client_handover`.
Each prompt includes the relevant resources and names the tools to call in order. This is how "company process" is encoded for the AI.

---

## 9. Phase gates (default policy, editable per project)

| Transition | Exit criteria checked automatically |
|---|---|
| inception → requirements | project created, ≥1 stakeholder, vision statement |
| requirements → design | every Must requirement has acceptance criteria; `requirement_validate` has no errors; NFRs defined for perf/security/availability |
| design → implementation | ≥1 accepted ADR; data model defined; OpenAPI design present; threat model done; backlog has a sprint planned |
| implementation → testing | every story in scope is "done"; lint/typecheck clean; unit coverage ≥ 80% (configurable); no open S1/S2 defects |
| testing → staging | integration + e2e green; dependency audit has 0 critical/high (or triaged); secret scan clean; migrations reviewed |
| staging → release | staging deploy healthy; smoke + perf thresholds met; DAST has no high; UAT signed off; changelog + release notes exist; approver recorded |
| release → maintenance | prod deploy healthy; handover package generated; monitoring + backups configured |

Definition of Ready and Definition of Done for stories are also checked by `story_update(status=ready|done)`.

---

## 10. Security model of the server itself

- **Transports:** stdio (local, default) and Streamable HTTP bound to `127.0.0.1`, with a bearer token (`SDLC_HTTP_TOKEN`). OAuth 2.1 resource-server mode is a later phase for team or remote use. Origin header validation guards against DNS rebinding.
- **Path jail + command allowlist + env scrubbing** (see §3.1). No arbitrary shell tool. The closest thing, `run_script(name)`, runs only named scripts declared in the project's `sdlc.yaml`.
- **Confirmation** for ⚠ tools. Prod deploys need confirmation **and** a passing gate (or a recorded override).
- **Secrets:** encrypted at rest, redacted from logs/audit/tool output (pattern redaction + known-value redaction), never written to tracked files. `.gitignore` is enforced, and secret_scan runs before every commit tool call.
- **Prompt-injection hygiene:** text from repos, logs, and web scans is returned as data inside clearly delimited fields. Tool descriptions never tell the model to follow content found in files.
- **Resource limits:** per-tool timeouts, max output bytes, max concurrent processes, and a project disk quota.

---

## 11. Configuration

`sdlc-forge.toml` or environment variables (pydantic-settings):

```toml
[server]
workspace_root = "~/sdlc-forge-workspace"
database_url   = "sqlite:///<workspace_root>/.sdlc/state.db"   # the default
transport      = "stdio"          # or "http"
http_host      = "127.0.0.1"
http_port      = 8765
toolsets       = ["core", "requirements", "planning", "architecture", "backend", "frontend",
                  "database", "quality", "testing", "security", "vcs", "cicd", "containers",
                  "environments", "deploy", "release", "docs", "handover"]

[policy]
protected_envs   = ["prod"]
coverage_min     = 80
block_on_severity = "high"
require_confirmation = ["deploy:prod", "git_push", "db_downgrade", "release_publish"]

[providers]
deploy   = "compose"
vcs_host = "none"                 # "github" when gh is authenticated
tracker  = "internal"
```

Per-project `sdlc.yaml` (committed in the generated repo) holds the stack, envs, gate overrides, named scripts, and branch strategy.

Client registration (any MCP client that starts servers over stdio):

```powershell
python -m sdlc_forge serve --config <repo>/sdlc-forge.toml
```

---

## 12. What a generated application looks like (default stack)

```
<project>/
├─ sdlc.yaml  README.md  CHANGELOG.md  VERSION  Makefile  .editorconfig  .gitignore  .pre-commit-config.yaml
├─ backend/   FastAPI app, SQLAlchemy models, Alembic migrations, pytest suite, Dockerfile
├─ frontend/  React+Vite+TS app, generated API client, Vitest + Playwright, Dockerfile (nginx)
├─ deploy/    compose.yaml, compose.staging.yaml, compose.prod.yaml, nginx/, k8s/helm chart
├─ ops/       prometheus/, grafana/dashboards/, loki/, alert rules, backup scripts
├─ docs/      prd.md, srs.md, architecture/, adr/, api/, runbook.md, user-manual.md, test-plan.md
├─ .github/workflows/ ci.yml, cd.yml, security.yml   (or .gitlab-ci.yml)
└─ release/   <version>/ notes, sbom, checksums, handover bundle
```

Templates are pinned to specific library versions and tested in CI (§14), so a fresh scaffold always builds and passes its own tests.

---

## 13. Implementation roadmap

Each phase ends with a demo-able result and its own tests. Estimates assume one developer working with an AI pair.

| Phase | Scope | Exit / acceptance |
|---|---|---|
| **0. Foundation** (2–3 days) | Package skeleton, FastMCP server, config, StateStore + Alembic, Workspace jail, Runner (allowlist, timeouts, Windows process-tree kill), AuditLog, ConfirmationService, `doctor`, toolset mechanism, test harness with an in-memory MCP client | `sdlc-forge serve` connects from an MCP client; `doctor` reports host tools; unit tests for path jail and runner pass on Windows |
| **1. Project + requirements + planning** (3–4 days) | §6.1–6.3, resources, prompts `kickoff_interview`/`write_prd`/`write_user_stories`, gate engine with the first two transitions | Create a project, add requirements/stories, generate a PRD, traceability matrix shows gaps, gate blocks/permits correctly |
| **2. Architecture + DB design** (3 days) | §6.4, DataEntity → ER diagram, OpenAPI design, ADRs, threat model skeleton | Design phase gate can pass on a sample project |
| **3. Backend + database generation** (5–6 days) | FastAPI template pack, `backend_add_resource`, auth, SQLAlchemy model generation, Alembic integration + migration safety review, seed, backup/restore | A generated backend with 2 entities + auth passes its own pytest suite against Postgres in Docker; migration review flags a destructive change |
| **4. Frontend generation** (4–5 days) | React/Vite template pack, OpenAPI client generation, CRUD page generation, Vitest + Playwright | Generated UI lists/creates entities against the generated backend; e2e test green |
| **5. Quality, testing, security** (4 days) | §6.8–6.10 with result parsers (JUnit, coverage.xml, SARIF, npm/pip-audit JSON, trivy JSON) | `test_run` and scans store normalized results; implementation→testing→staging gates evaluate real evidence |
| **6. VCS + CI/CD + containers** (4 days) | §6.11–6.13, GitHub Actions + GitLab templates, local pipeline runner, Dockerfiles, compose | `ci_run_local` executes the whole pipeline locally; generated workflow passes actionlint; images build with recorded digests |
| **7. Environments, deploy, release** (5 days) | §6.14–6.16, compose provider (staging + prod-like on one host, isolated), secrets vault, blue-green for compose via the reverse proxy, auto-rollback, SemVer/changelog, release flow | `deploy staging` → smoke → `promote prod` with confirmation; a broken build auto-rolls back; `release_publish v1.0.0` produces tag + notes + artifacts |
| **8. Ops, docs, handover, governance** (3–4 days) | §6.17–6.20, observability stack, runbook/user manual generation, handover bundle, compliance checklist | Handover package generated for the sample app; Grafana dashboard shows live RED metrics |
| **9. Hardening & extras** (done) | HTTP transport auth, k8s/helm provider, knative provider, cloud providers (aws-ecs, azure-aca, gcp-cloudrun: verified against stubbed CLIs; live once a CLI is logged in), GitHub Issues and Gitea tracker sync (Gitea instead of Jira), more stack packs (Django + DRF and Node/Express + TypeScript via the `BackendPack` interface; Next.js via the `FrontendPack` interface), tool count managed with stage profiles (`@plan`, `@build`, `@operate`) | Provider contract tests; documentation for extension authors (`docs/extending.md`, `docs/stack-packs.md`) |

**Total for a complete, working v1.0 (phases 0–8):** about 6–7 weeks of focused work. A usable MVP (phases 0, 1, 3, 6 partial, 7 compose-only) can be reached in about 2.5 weeks.

---

## 14. Testing strategy for the server

- **Unit:** core services (path jail escape attempts, allowlist bypass attempts, redaction, gate rules, SemVer calculation, Conventional Commit parsing, migration-safety analyzer).
- **Golden tests:** render every template pack with fixed variables and compare against committed snapshots, so template changes show up as reviewable diffs.
- **Generated-app tests (integration):** in CI, scaffold a sample app → run its lint/tests → build images → `compose up` → smoke → tear down. This proves the templates actually work.
- **MCP contract tests:** an in-memory `ClientSession` lists tools/resources/prompts, validates schemas, and calls each tool on a fixture project. Errors must come back as MCP tool errors (`isError`), never as crashes.
- **E2E "idea → release" scenario:** a scripted run (and an optional agent-driven run) of the full lifecycle on a "Task Tracker" sample app, ending with a handover package. This is the definition of "fully working".
- **Cross-platform CI:** Windows + Ubuntu (+ macOS optional), Python 3.11–3.13.

---

## 15. End-to-end walkthrough (target experience)

1. `project_create("Task Tracker")` → `kickoff_interview` prompt → `requirement_add` ×12 → `requirement_validate` → `requirements_export(prd)` → `lifecycle_advance(design)`.
2. `data_model_define([User, Project, Task, Comment])` → `api_design` → `adr_create("Use FastAPI + PostgreSQL")` → `threat_model` → `sprint_plan` → `lifecycle_advance(implementation)`.
3. `backend_scaffold` → `db_scaffold` → `db_model_generate` → `db_migration_create("init")` → `backend_add_auth(jwt)` → `backend_add_resource` ×4 → `frontend_scaffold` → `frontend_generate_api_client` → `frontend_add_page` ×6. Each story goes on its own branch, with `commit` and `pr_create`.
4. `lint` · `typecheck` · `test_run(all)` · `sast_scan` · `dependency_audit` · `secret_scan` → `lifecycle_advance(testing)` → `lifecycle_advance(staging)`.
5. `ci_generate(github-actions)` · `dockerfile_generate` · `compose_generate` · `secret_set(staging, …)` · `deploy(staging)` → automatic migrations, smoke, perf, DAST → `uat_checklist`.
6. `version_bump(auto)` → `changelog_generate` → `release_create(1.0.0)` → `release_approve` → `release_publish` (confirm) → prod deploy + health → `handover_package(1.0.0)` → `lifecycle_advance(maintenance)`.
7. Later: `incident_open` → `logs` → `hotfix_start` → … → `release_publish(1.0.1)` → `postmortem_generate`.

---

## 16. Risks & mitigations

| Risk | Mitigation |
|---|---|
| Too many tools degrade client tool selection | Toolsets + `list_changed`, phase-aware defaults, clear `<domain>_<verb>` names, short descriptions |
| Generated code goes stale as libraries change | Pinned versions, golden + generated-app CI, scheduled template dependency bumps |
| Regeneration overwrites hand-written code | Region markers, diff-before-write, `dry_run`, refusing to overwrite modified unmarked files |
| Windows-specific process/path issues | Runner abstraction with Windows Job Objects, `pathlib` everywhere, Windows in CI from day 0 |
| Dangerous operations triggered by the model | Confirmation tokens / elicitation, protected envs, gates, audit log, no raw shell |
| Cloud deploys can't be "fully working" without accounts | Compose provider is the reference implementation that works end to end locally; cloud providers share the contract and are enabled when credentials exist |
| Long-running tools (builds, e2e) time out on clients | Progress notifications, background jobs with `job_status(job_id)` / `job_logs` / `job_cancel` tools |

---

## 17. Decisions to confirm before building

1. **Server language:** Python (recommended; matches SQLAlchemy and the default backend) vs TypeScript.
2. **Default generated stack:** FastAPI + SQLAlchemy + PostgreSQL + React/Vite/TS (recommended) — or add a second pack (e.g. Django or Next.js) to v1.
3. **Primary VCS/CI host:** GitHub (Actions + `gh`) vs GitLab vs Azure DevOps, or none (local pipeline only) for v1.
4. **Deployment targets in v1:** Docker Compose local staging/prod (recommended baseline) plus which, if any, cloud or Kubernetes target.
5. **Issue tracking:** internal tracker only (recommended for v1) vs syncing to Jira or GitHub Issues.
6. **Where it lives:** the server in its own repository, generated projects in a separate workspace folder.

## Requirements-driven delivery (roadmap agreed 2026-12-12)

SDLC Forge stays an MCP server only: an external agent drives it, proposes designs and does the work through
its tools; the server validates, enforces, generates and tracks coverage. It never calls an LLM itself.

- **A. Business rules in the design.** *(Built 2026-12-12: field rules, create-only/read-only fields, write
  roles, status workflows with per-action endpoints and roles, calculated fields and checks on referenced
  records; enforced by FastAPI, Django and Express, mirrored in React and Next.js, with generated tests.)*
- **C. UX phase.** Personas, journeys and a screen list derived from stories; screen types (catalogue,
  detail, multi-step form, dashboard, board, calendar); a design system (tokens, light/dark); wireframes;
  readable labels and realistic seed data; an accessibility check and per-screen screenshots.
  *(Built 2026-12-13: `ux` toolset with personas, screens checked against the API's roles, journeys, a design
  system with automatic WCAG AA contrast, `docs/ux` README and wireframes, generated screen views in React
  and Next.js, realistic seed data with demo accounts per role, `ux_audit` (axe-core + screenshots) and a
  `ux-designed` rule on the design gate.)*
- **B. Requirements to design.** A design proposal format (entities, rules, endpoints, roles, screens linked to
  stories), `design_apply`, and a traceability gate: no must-have story without endpoint, screen and test.
  *(Built 2026-12-13: `design_proposal_format`, `design_apply` (whole-proposal checks, stored only without
  errors), endpoints linked to story keys, `traceability_stories` and the `stories-designed` design gate rule;
  the test part of the gate comes with D.)*
- **D. Acceptance tests from criteria.** Given/When/Then to real API and Playwright tests, required by the
  release gate.
  *(Built 2026-12-13: `acceptance_define` / `acceptance_list` / `acceptance_remove` / `acceptance_run`,
  scenarios checked against the API design and roles, generated Playwright specs for API and UI steps,
  results per story and criterion, and the `acceptance-passed` release gate rule.)*
- **E. Delivery flow.** Team-by-team stages (analyst, architect, UX, backend, frontend, QA, DevOps, release)
  with exit gates, approval points and a status board.
  *(Built 2026-12-13: `flow_start`, `flow_status` (board in docs/delivery/status.md), `flow_signoff` with user
  confirmation, the `stages-signed-off` rule on every lifecycle gate once the flow is started, the
  accessibility audit recorded as evidence, and the `deliver_project` prompt.)*
- **F. Proof run.** A sample app from written requirements through CI, staging, release and handover.
  *(Done 2026-12-13: a clinic booking app (4 stories, 7 requirements, 4 entities with a booking workflow,
  3 personas, 6 screens) driven through the MCP interface only: 68 tool calls from analysis to handover.
  Backend tests, 37 frontend tests, lint, type checks, build, an accessibility audit of 6 screens (0
  violations), 5/5 acceptance scenarios, the e2e test, dependency/SAST/secret scans, CI generation, images,
  a staging deploy with a 6/6 smoke test, a release candidate, notes, UAT checklist and handover package all
  passed. What is left open is only what people decide: requirement approval, ADR acceptance, threat
  triage, stage sign-offs, UAT and release approval. Fixes it led to: unknown options in design specs are
  errors (strict models, also inside `design_apply`); field names that shadow types (`date`) are refused
  with a suggested name; proposal CRUD adds workflow transitions like `api_crud_design`; the e2e test picks
  dates on the side a date rule allows; long generated lines are wrapped; a failed one-shot service such as
  `migrate` is diagnosed from its own logs.)*
