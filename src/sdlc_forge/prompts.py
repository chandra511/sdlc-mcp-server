"""MCP prompts: guided workflows that tell the AI client which tools to use, in order."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sdlc_forge.app import App

_CONFIRM_RULE = (
    "Never approve requirements, override a gate, or pass force=true on your own: those are the user's "
    "decisions. Ask, and record their reason."
)


def register(app: App) -> None:
    server = app.server

    @server.prompt(name="getting_started", title="Get started with SDLC Forge")
    def getting_started(goal: str = "build and release a new application") -> str:
        """Orient a new session: check prerequisites, see available toolsets, and plan the next steps."""
        return f"""You are working with the SDLC Forge MCP server. The user's goal: {goal}.

1. Call `doctor`. If any required prerequisite is missing, tell the user exactly what to install and stop.
2. Call `toolsets_list` to see which lifecycle areas have tools today ("available") and which are planned.
3. Read the `sdlc://standards/definition-of-done` and `sdlc://standards/git-workflow` resources.
4. Propose a short plan that follows the lifecycle: requirements -> design -> implementation ->
   testing -> staging -> release -> maintenance, using only tools that are available.
5. For any tool that returns status "confirmation_required", show the summary to the user and wait for
   their explicit approval before calling again with the confirm_token.
"""

    @server.prompt(name="kickoff_interview", title="Project kickoff interview")
    def kickoff_interview(idea: str, project: str | None = None) -> str:
        """Interview the user to turn an idea into a project with a vision and stakeholders (inception)."""
        target = (
            f"The project `{project}` already exists; read `sdlc://projects/{project}/status` first."
            if project
            else "No project exists yet; you will create it with `project_create`."
        )
        return f"""Run a project kickoff interview for this idea: "{idea}".
{target}

Ask the user, a few questions at a time (do not invent answers):
1. Problem and goal: what problem does this solve, for whom, and how will we know it worked (success metrics)?
2. Users: who are the user groups, and what does each need to do?
3. Scope: what is in the first release, and what is explicitly out?
4. Stakeholders: who is the client / product owner / sponsor? Who signs off (Accountable)? Who else is
   consulted or informed?
5. Constraints: deadline, budget, required technologies, hosting, compliance (e.g. GDPR), integrations.
6. Quality expectations: expected users and load, response times, uptime, security and data sensitivity.
7. Methodology: Scrum (sprints) or Kanban? Sprint length and team capacity?

Then:
- `project_create` (if needed) with a one-paragraph `vision` that states the problem, users and outcome.
- `stakeholder_add` for each stakeholder, with one 'A' in RACI.
- `risk_add` for risks you heard (probability and impact 1-5).
- Note constraints and quality expectations; they become requirements in the `write_prd` step.
- `lifecycle_gates` to check the inception -> requirements gate. If it passes and the user agrees,
  `lifecycle_advance` to 'requirements'.
{_CONFIRM_RULE}
"""

    @server.prompt(name="write_prd", title="Write the requirements and PRD")
    def write_prd(project: str) -> str:
        """Elicit and record requirements, validate them, and produce the PRD and SRS."""
        return f"""Capture the requirements for project `{project}` and produce its PRD.

1. Read `sdlc://projects/{project}/status` and `sdlc://projects/{project}/requirements`.
2. With the user, list functional requirements. For each one call `requirement_add` with:
   - a short, specific title ("Users can reset their password by email"), a description,
   - a MoSCoW priority (must/should/could/wont),
   - testable acceptance criteria (observable outcomes, with numbers where relevant).
3. Add non-functional requirements (type non_functional) with an nfr_category and a measurable target, at
   least for performance (e.g. "p95 API latency < 300 ms at 200 concurrent users"), security (e.g.
   "passwords hashed with argon2; OWASP ASVS L1 controls"), and availability (e.g. "99.5% monthly uptime").
   Add others that matter (accessibility, compliance, data retention, observability).
4. Add constraints (type constraint): mandated technology, hosting, deadlines, regulations.
5. Run `requirement_validate`. Fix every error and as many warnings as reasonable, by rewording with the user.
6. Show the user the MUST requirements and ask them to approve; then `requirements_approve` with the keys
   they approved.
7. `requirements_export` with format "prd", then "srs". Tell the user where the files are.
8. `lifecycle_gates` for requirements -> design; if it passes and the user agrees, `lifecycle_advance`.
{_CONFIRM_RULE}
"""

    @server.prompt(name="write_user_stories", title="Break requirements into user stories")
    def write_user_stories(project: str, requirement_keys: str = "") -> str:
        """Turn requirements into epics, Gherkin user stories and tasks, ready for sprint planning."""
        scope = (
            f"Only these requirements: {requirement_keys}."
            if requirement_keys
            else "All approved requirements without stories (see `traceability_matrix` gaps)."
        )
        return f"""Create the backlog for project `{project}`. {scope}

1. Read `sdlc://projects/{project}/requirements` and call `traceability_matrix` to find uncovered
   requirements.
2. Group related requirements into epics (`epic_create`).
3. For each requirement, write one or more user stories (`story_create`) that are INVEST: independent,
   negotiable, valuable, estimable, small (<= 8 points ideally, never > 13), testable.
   - Statement: as_a (a real user role), i_want (the capability), so_that (the benefit).
   - Acceptance criteria in Gherkin: "Given <context> When <action> Then <observable outcome>".
     Cover the happy path and the important error cases.
   - Link requirement_keys.
4. Estimate: use `estimate_assist` as an anchor, agree the points with the user, set them with `story_update`.
5. Break each story into tasks (`task_create`): backend, frontend, database migration, tests, docs.
6. Mark stories that meet the Definition of Ready as 'ready' (`story_update` status 'ready'); fix gaps it
   reports instead of forcing.
7. Run `traceability_matrix` again; there should be no 'requirement-without-story' gaps for MUST requirements.
{_CONFIRM_RULE}
"""

    @server.prompt(name="plan_sprint", title="Plan a sprint")
    def plan_sprint(project: str, sprint_name: str = "Sprint 1", length_days: int = 14) -> str:
        """Plan the next sprint from ready stories within the team's capacity."""
        return f"""Plan "{sprint_name}" ({length_days} days) for project `{project}`.

1. `sprint_list` for history and average velocity; `story_list` with status "ready" and unplanned_only.
2. Agree the sprint goal, start date and capacity with the user. Without history, use capacity the user
   gives (points the team believes it can finish); with history, start from the average velocity.
3. `sprint_create`, then `sprint_plan` with stories in priority order (MUST first) until capacity is reached.
4. `risk_list` and mention any high risks that affect this sprint.
5. When the user confirms, `sprint_start`. At the end of the sprint, `sprint_close` (carry unfinished stories
   over or back to the backlog) and `roadmap_generate`.
{_CONFIRM_RULE}
"""

    @server.prompt(name="design_architecture", title="Design the architecture")
    def design_architecture(project: str) -> str:
        """Turn the approved requirements into components, decisions and a C4 model."""
        return f"""Design the architecture of project `{project}` (phase: design).

1. Read `sdlc://projects/{project}/requirements` and `sdlc://projects/{project}/status`. Note the NFRs and
   constraints: they drive the architecture more than the features do.
2. Propose 1-2 options to the user (e.g. modular monolith vs services), with trade-offs against the NFRs,
   team size and budget. Prefer the simplest design that meets the NFRs.
3. Model the chosen option with `component_add`:
   - person: each user role; external: each third-party system (email, payments, identity provider)
   - frontend, service (API), worker, database, cache, queue, storage, gateway as needed, each with a
     concrete technology (default stack: React + Vite + TypeScript, FastAPI, PostgreSQL)
   - relations with labels and protocols (e.g. HTTPS/JSON, SQL over TLS)
4. Record each significant decision with `adr_create` (use the `write_adr` prompt): architecture style,
   language/framework, database, authentication approach, hosting/deployment.
5. Check the picture with `architecture_diagram` (context and container) and show it to the user.
6. Continue with `design_data_model`, then `design_api`, then `design_review`.
{_CONFIRM_RULE}
"""

    @server.prompt(name="write_adr", title="Write an architecture decision record")
    def write_adr(project: str, decision_topic: str) -> str:
        """Draft an ADR in MADR format for one decision."""
        return f"""Write an ADR for project `{project}` about: {decision_topic}.

1. Context: the problem, the forces (requirements, NFRs, constraints, team skills, cost, time) and why a
   decision is needed now. Reference requirement keys.
2. Options: at least two realistic options, each with pros and cons stated against those forces.
3. Decision: the chosen option and the main reason, in one or two sentences.
4. Consequences: what becomes easier, what becomes harder, follow-up work, and risks.
5. Call `adr_create` with status "proposed". Show it to the user. Only after they agree, call `adr_update`
   with status "accepted" and the deciders' names.
{_CONFIRM_RULE}
"""

    @server.prompt(name="design_data_model", title="Design the data model")
    def design_data_model(project: str) -> str:
        """Derive entities, fields and relations from the requirements and stories."""
        return f"""Design the data model for project `{project}`.

1. Read the requirements and backlog (`sdlc://projects/{project}/requirements`, `.../backlog`). List the nouns
   the system must store and the rules about them (uniqueness, required fields, lifecycles/statuses, who owns
   what, multi-tenancy).
2. Call `data_model_define` with all entities at once:
   - PascalCase entity names, snake_case fields; strings with max_length; money as decimal(12,2); status
     fields as enum with enum_values; emails as type email.
   - Ownership and links as relations: many_to_one (adds <name>_id), with on_delete chosen deliberately
     (cascade for owned children, restrict for referenced data, set_null only for optional links).
   - Unique constraints and indexes for lookups and for columns you will filter or sort by.
3. Fix every error from the validation report; discuss warnings with the user.
4. Show the ER diagram (`data_model_diagram`) and confirm it with the user.
5. Record decisions with real trade-offs (e.g. soft delete, UUID vs integer ids, multi-tenancy) as ADRs.
{_CONFIRM_RULE}
"""

    @server.prompt(name="design_api", title="Design the API")
    def design_api(project: str) -> str:
        """Design REST endpoints from the stories and the data model, producing an OpenAPI contract."""
        return f"""Design the API for project `{project}`.

1. For each entity users manage directly, start with `api_crud_design` (list/create/get/update/delete);
   drop operations the requirements do not need.
2. Add the non-CRUD endpoints the stories need with `api_design`: authentication (POST /api/v1/auth/login,
   /auth/refresh, /auth/logout, /auth/register as needed), actions as sub-resources
   (e.g. POST /api/v1/tasks/{{task_id}}/complete), search/filter query parameters, health endpoints.
   Set auth_required and roles deliberately, and link requirement_keys for traceability.
3. Run `api_validate` and fix all errors; justify or fix warnings (public writes, missing version prefix).
4. The contract is written to docs/api/openapi.yaml. Summarise the endpoints for the user.
{_CONFIRM_RULE}
"""

    @server.prompt(name="design_review", title="Run the design review")
    def design_review_prompt(project: str) -> str:
        """Close the design phase: threats, NFR measures, review findings, gate."""
        return f"""Run the design review for project `{project}`.

1. `threat_model_generate`, then go through `threat_list` with the user. For each threat with score >= 12,
   agree a concrete mitigation and set it with `threat_update` (status 'mitigating' if planned, 'mitigated' if
   already in the design). Accepting a risk is the user's decision; record their reason.
2. `nfr_checklist`: for each NFR, record the concrete measures with `nfr_address` (use the suggestions as a
   starting point, but make them specific to this design).
3. `design_review`: fix the errors, discuss warnings, and ask the user the reviewer questions that apply.
4. `architecture_document` to write docs/architecture/README.md and docs/security/threat-model.md.
5. Make sure a sprint is planned (`plan_sprint` prompt), then `lifecycle_gates` for design -> implementation.
   If it passes and the user agrees, `lifecycle_advance` to 'implementation'.
{_CONFIRM_RULE}
"""
