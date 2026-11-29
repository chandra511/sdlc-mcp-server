# SDLC Forge

An MCP server that runs the software delivery lifecycle (requirements, design, backend, frontend,
database, testing, security, CI/CD, environments, deployment, release and handover) as tools an AI
client can call. See [PLAN.md](PLAN.md) for the full design and roadmap.

**Status: Phases 0-2 done.** The `core`, `project`, `requirements`, `planning` and `architecture`
toolsets work, plus threat modelling in `security` (74 tools). The other toolsets are listed as `planned`
until their phase lands.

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
