# SDLC Forge

SDLC Forge is an **MCP server** that lets an AI agent build and ship real software the way a software company
does. The agent connects to the server and calls its tools. The server covers requirements, design, code
generation, testing, security scans, CI/CD, deployment, release and handover.

The server contains **no AI model**. The agent (any MCP client) does the thinking: it talks to you, writes
requirements, proposes a design and writes custom business logic. The server does the work that must be
correct and repeatable:
- validates what the agent proposes;
- generates working code from tested templates;
- runs the real tools (pytest, eslint, alembic, docker, git, trivy and others);
- records the evidence;
- refuses to move a project forward until the evidence is there.

```mermaid
flowchart LR
    You([You]) <--> Agent["AI agent<br/>(any MCP client)"]
    Agent <-- "MCP: 267 tools,<br/>prompts, resources" --> Forge["SDLC Forge server"]
    Forge --> WS[("Workspace<br/>one folder per project:<br/>code, docs, CI, compose")]
    Forge --> DB[("State database<br/>requirements, stories, gates,<br/>test runs, scans, audit log")]
    Forge --> Tools["Real tools<br/>python, node, docker, git,<br/>alembic, trivy, kubectl ..."]
    Forge -.optional.-> Gitea["Self-hosted Gitea<br/>git, issues, PRs,<br/>CI runner, registry"]
```

## What it does

You describe an application. The agent uses SDLC Forge to take it through these stages:

| Stage | What happens | Example tools |
|---|---|---|
| Requirements | Stakeholders, requirements, user stories with Given/When/Then criteria, ambiguity checks, approval | `requirement_add`, `story_create`, `requirement_validate`, `requirements_approve` |
| Design | Data model with business rules, REST API, UX (personas, screens, journeys), ADRs, threat model, design review | `design_apply`, `data_model_define`, `api_design`, `ux_screens_define`, `design_review` |
| Build | A complete backend and frontend generated from the design, database migrations, seed data | `backend_scaffold`, `backend_generate`, `frontend_generate`, `db_migration_create`, `db_seed` |
| Quality | Unit, API and end-to-end tests, coverage, lint, types, acceptance tests from the stories' criteria | `test_run`, `acceptance_run`, `quality_lint`, `ux_audit` |
| Security | SAST, dependency audit, secret scan, container scan, DAST, SBOM, licences | `sast_scan`, `dependency_audit`, `container_scan`, `dast_scan` |
| Delivery | Git, CI pipelines, Docker images, staging and production environments, deploy, rollback | `ci_generate`, `image_build`, `deploy`, `smoke_test`, `rollback` |
| Release | Versioning, release notes, UAT checklist, client approval, publish, handover package | `release_create`, `uat_checklist`, `release_approve`, `handover_package` |
| Operations | Health, logs, backups, disaster-recovery drill, incidents, SLOs, alerts | `env_health`, `db_backup`, `dr_drill`, `incident_open`, `slo_define` |

Every tool is listed with a one-line description in [docs/tools.md](docs/tools.md).

### What a generated application contains

The design becomes a full application, not a skeleton:
- **Backend:** FastAPI (default), Django + DRF, or Express + TypeScript.
  - CRUD for every entity, with authentication and roles.
  - Business rules enforced on the server: validation, computed fields, workflows, ownership.
  - Migrations, seed data, and tests with at least 80% coverage.
- **Frontend:** React + Vite (default) or Next.js.
  - List, detail and form pages for every entity, with login and role-aware actions.
  - Accessibility checks and Playwright end-to-end tests.
- **Delivery files:** Dockerfiles, Docker Compose, Kubernetes manifests or a Helm chart, and CI pipelines for
  GitHub Actions and Gitea Actions.

Code you write by hand (custom endpoints, extra pages) sits in separate files. Regenerating from an updated
design never overwrites it.

### Gates: nothing moves forward without evidence

Each project moves through `inception -> requirements -> design -> implementation -> testing -> staging ->
release -> maintenance`. Each step is a **gate**: a list of rules checked against recorded evidence. Some
examples:
- every MUST requirement has acceptance criteria and is approved;
- the design covers every story;
- tests are green with at least 80% coverage, and no endpoint is still a stub;
- no high-severity security findings;
- the staging deploy is healthy and UAT is signed off.

A failing rule says what is missing and which tool fixes it.

### Phase order: the agent can't jump ahead

Tools belong to phases too. A tool that changes a project only runs once the project has reached that
tool's phase. For example:
- generating code waits for implementation;
- deploying to staging waits for staging;
- deploying to production and publishing a release wait for release.

A call made too early is refused, and the refusal is a repair plan. It gives the phase the tool belongs
to, each check that the project's next gate still fails with the tool that fixes it, and which tools from
the same toolset can run now. Some calls are not limited:
- read-only tools (lists, status, validation, diagrams) run in any phase;
- going back is allowed, so a project in testing can still fix its design and regenerate code.

`phase_tools` lists what can run now and when the rest unlocks. Refusals are recorded in the audit log.
The tool list follows the same phases (see How it works inside), so the agent mostly sees only the
tools that fit.
Turning the rule off for a project (`policy_set require_phase_order false`) needs your confirmation
and a reason.

Some decisions are always yours, never the agent's:
- sign-offs, requirement approval and release approval;
- overriding a gate, which needs a recorded reason;
- production deploys, pushes and destructive database operations.

The server asks for these with a single-use confirmation token. The agent must show it to you, and only your
answer releases the action.

### Safety

- **Workspace:** file access is confined to the workspace (no `..`, absolute paths or symlink escapes).
- **Commands:** run from an allowlist, without a shell, with timeouts.
- **Secrets:** stored in an encrypted vault and removed from all output.
- **Audit log:** every tool call is recorded.

## How it works inside

| Part | Where | Role |
|---|---|---|
| MCP server | `src/sdlc_forge/app.py`, `cli.py` | Serves tools, prompts and resources over stdio or Streamable HTTP (bearer token) |
| Tools | `src/sdlc_forge/tools/` | One module per toolset (23 toolsets). Thin: they validate input and call services |
| Services | `src/sdlc_forge/services/` | The logic: requirements checks, design validation, code generators, gates, deploy providers, Gitea |
| Stack packs | `services/packs/`, `templates/` | Jinja2 templates and generators for each backend and frontend stack |
| Core | `src/sdlc_forge/core/` | Workspace jail, command runner, confirmations, secrets vault, redaction, audit, background jobs |
| State | `src/sdlc_forge/db/` | SQLAlchemy models and Alembic migrations (SQLite by default, PostgreSQL optional) |
| Guidance | `prompts.py`, `playbooks/`, `standards/` | Prompts that walk the agent through each stage; playbooks and engineering standards |
| Tests | `tests/` | Over 300 tests. The slow ones generate, install, test and deploy real applications |

The agent sees only the tools for the phase of the project it is working on. Of 267 tools, 60 are listed
during inception and 107 during design; the build and delivery phases list 139 to 182. When the project
moves to another phase, the list switches and the client is told. Toolsets the agent loads itself
(`toolsets_enable`, or a profile such as `@build`) stay listed across switches. Setting
`toolsets_follow_phase = false` lists a fixed set (`toolsets`) instead.

## Requirements

- **Required:** Python 3.11+ and git.
- **Generating and testing apps:** Node.js 22.
- **Environments, deploys and the optional Gitea:** Docker.
- **Optional, per feature:** kubectl/helm (Kubernetes), trivy (container scans), and the AWS, Azure or Google
  Cloud CLIs.

Run `sdlc-forge doctor` to see what is installed and which features it enables.

## Install

```powershell
git clone https://github.com/chandra511/sdlc-mcp-server.git
cd sdlc-mcp-server
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
.venv\Scripts\sdlc-forge doctor --config sdlc-forge.toml
```
On Linux or macOS use `.venv/bin/` instead of `.venv\Scripts\`.

Settings live in `sdlc-forge.toml`:
- the workspace folder where projects are created;
- the state database;
- the policy: coverage minimum, the severity that blocks, and which actions need confirmation;
- the deploy provider.

Any key can be overridden with an environment variable (`SDLC_POLICY__COVERAGE_MIN=90`).

## Connect an agent

### Option 1: local client over stdio (simplest)

Most MCP clients can start a local server. Give the client this command:

```powershell
<repo>\.venv\Scripts\sdlc-forge.exe serve --config <repo>\sdlc-forge.toml
```

Clients configured with an `mcpServers` JSON file:

```json
{
  "mcpServers": {
    "sdlc-forge": {
      "command": "<repo>\\.venv\\Scripts\\sdlc-forge.exe",
      "args": ["serve", "--config", "<repo>\\sdlc-forge.toml"]
    }
  }
}
```

### Option 2: one shared server over HTTP

Run the server once and connect any number of clients to it:

```powershell
$env:SDLC_HTTP_TOKEN = "<a long random string>"
.venv\Scripts\sdlc-forge serve --config sdlc-forge.toml --transport streamable-http
```
The endpoint is `http://127.0.0.1:8765/mcp`. Every request needs `Authorization: Bearer <token>`. The token
can also come from a file (`http_token_file`); `serve --log-file` writes a rotated log.

### Option 3: always-on service, with Gitea

```powershell
.venv\Scripts\python scripts\forge-setup.py               # Gitea + Actions runner in Docker (optional)
.venv\Scripts\python scripts\service.py install           # SDLC Forge starts at logon, restarts on failure
.venv\Scripts\python scripts\service.py mcp-json D:\work  # writes .mcp.json for project-scoped clients
```
This uses its own config at `~/.sdlc-forge/sdlc-forge.toml`, so every client sees the same projects. See
[docs/going-live.md](docs/going-live.md) for the full setup, the Linux equivalent, and cloud credentials.

### First conversation

Once connected, ask the agent to run the `getting_started` prompt, or say something like:

> Use SDLC Forge to build a booking app for a small clinic: patients book appointments, staff confirm them.

The `deliver_project` prompt tells the agent how to run the whole delivery:
1. Start the flow (`flow_start`) and ask you who owns each stage.
2. Gather requirements and stories, then ask you to approve them.
3. Propose one design (data model, API, UX), checked by `design_review`.
4. Generate the backend and frontend, migrate, seed and test.
5. Turn every acceptance criterion into an end-to-end test, and run it.
6. Set up CI, run the scans, deploy to staging and smoke-test it.
7. Ask you for UAT sign-off and release approval, then publish and package the handover.

`flow_status` is the status board at any point. It shows each stage, its checks, what blocks it, and the next
tool to call.

## Documentation

| Document | What's in it |
|---|---|
| [docs/tools.md](docs/tools.md) | Every tool, by toolset, with a one-line description (generated) |
| [docs/reference.md](docs/reference.md) | Detailed reference by area: what each toolset does, gate rules, generated app contents, limits, how each area was verified |
| [docs/stack-packs.md](docs/stack-packs.md) | The backend and frontend stacks, and what each generates |
| [docs/going-live.md](docs/going-live.md) | Running as a service, Gitea, deploy targets, cloud credentials |
| [docs/extending.md](docs/extending.md) | Adding a stack pack, a deploy provider or a toolset |
| [docs/design-history.md](docs/design-history.md) | The original design document and build roadmap, kept for history |

## Development

```powershell
.venv\Scripts\python -m pytest
.venv\Scripts\ruff check src tests
.venv\Scripts\mypy
```

- **Golden template tests:** `tests/integration/test_golden_templates.py` generates the backend and frontend
  of four presets (FastAPI, Django and Express with React, and FastAPI with Next.js) from one fixed design
  and compares every file with `tests/golden/<preset>/`. After an intended template change, refresh the
  snapshots and review their diff before committing:
  `$env:SDLC_UPDATE_GOLDEN = "1"; .venv\Scripts\python -m pytest tests/integration/test_golden_templates.py`.
  The snapshots are data: pytest and ruff skip `tests/golden`.
- **CI:** `.gitea/workflows/ci.yml` runs on the self-hosted Gitea Actions runner (Ubuntu 24.04 job image):
  `ruff check`, `ruff format --check` and mypy, then the test suite on Python 3.11, 3.12 and 3.13. Windows
  is covered by running the suite locally. Run `.venv\Scripts\ruff format src tests` before committing.
