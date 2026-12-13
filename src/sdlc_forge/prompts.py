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

    @server.prompt(name="deliver_project", title="Deliver an application from requirements")
    def deliver_project(project: str) -> str:
        """Run the whole delivery like a software company: team stages with exit checks and sign-offs."""
        return f"""Deliver project `{project}` from its requirements to a released, handed-over application.

Start the delivery flow with `flow_start` (ask the user who owns each stage) and keep `flow_status` as the
status board: it shows every team stage, its exit checks with the tool to use next, and what blocks the
current phase. Work stage by stage, and at the end of each ask the stage's approver to sign off
(`flow_signoff`, confirmed by the user), then `lifecycle_advance`.

1. Analysis (product owner): `kickoff_interview`, `write_prd`, `write_user_stories`: requirements with
   acceptance criteria, approved by the client; MUST stories with Given/When/Then criteria.
2. Architecture (tech lead) and UX (design lead): one design proposal (`design_proposal_format`,
   `design_apply`): the data model with every business rule, the API, personas, screens and journeys,
   each linked to its stories; ADRs, threat model and NFR measures (`design_review`).
3. Backend and frontend (tech lead, design lead): `backend_scaffold`, `backend_add_auth`, `backend_generate`,
   `frontend_scaffold`, `frontend_generate`, migrations and seed; `test_run`, `quality_lint`,
   `quality_typecheck`; `ux_audit` for accessibility. Implement custom endpoints in the services.
4. QA (QA lead): `acceptance_define` for every criterion, `acceptance_run`; fix failures or log defects.
5. DevOps (DevOps lead): CI (`ci_generate`), scans, containers, staging deploy and smoke test.
6. Release (product owner): UAT checklist, `release_approve` with the client's name, notes, publish,
   `handover_package`.

Report progress with the board after each stage. Sign-offs, approvals and overrides are the user's.
{_CONFIRM_RULE}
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
6. Continue with `design_data_model`, then `design_api`, then `design_ux`, then `design_review`. Or, for a
   new project, write all three as one proposal (`design_proposal_format`), link every endpoint and screen
   to its stories, check it with `design_apply` (dry_run) and store it once it has no errors.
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
   - Every business rule the requirements state, as data the generated app enforces (never as a comment):
     min/max, min_length, pattern (with an example), date_rule (e.g. a pickup date in the future),
     access create_only/read_only, write_roles (who may set a field), a `workflow` for each status field
     (transitions with from/to/roles), `computed` fields (e.g. total = quantity * product.price) and
     `checks` on referenced records (e.g. the product must be available). Give fields human labels.
   - `examples` for text fields whose sample data would otherwise read like "name-1" (product names, titles):
     the seed data and the wireframes use them, so the demo looks like the real business.
3. Fix every error from the validation report; discuss warnings with the user.
4. Show the ER diagram (`data_model_diagram`) and confirm it with the user.
5. Record decisions with real trade-offs (e.g. soft delete, UUID vs integer ids, multi-tenancy) as ADRs.
{_CONFIRM_RULE}
"""

    @server.prompt(name="design_api", title="Design the API")
    def design_api(project: str) -> str:
        """Design REST endpoints from the stories and the data model, producing an OpenAPI contract."""
        return f"""Design the API for project `{project}`.

1. For each entity users manage directly, start with `api_crud_design` (list/create/get/update/delete, plus
   one endpoint per workflow action with that action's roles); drop operations the requirements do not need.
2. Add the non-CRUD endpoints the stories need with `api_design`: authentication (POST /api/v1/auth/login,
   /auth/refresh, /auth/logout, /auth/register as needed), state changes as workflow transitions in the data
   model (not hand-written endpoints), search/filter query parameters, health endpoints.
   Set auth_required and roles deliberately, and link requirement_keys for traceability.
3. Run `api_validate` and fix all errors; justify or fix warnings (public writes, missing version prefix).
4. The contract is written to docs/api/openapi.yaml. Summarise the endpoints for the user.
{_CONFIRM_RULE}
"""

    @server.prompt(name="design_ux", title="Design the user experience")
    def design_ux(project: str) -> str:
        """Personas, screens per task, journeys and the design system, checked against the API and roles."""
        return f"""Design the user experience for project `{project}` (after the data model and the API).

1. Personas (`ux_personas_define`): one per kind of user in the stories, each with the app role it signs in
   with (a value of User.role; `visitor` for people who are not signed in), goals, frustrations and devices.
2. Screens (`ux_screens_define`), one per task a persona does, not one per table. Pick the type that fits:
   `catalogue` (cards to browse and pick, with an `action` that starts a form prefilled with the card),
   `wizard` (a create form in steps), `form`, `list`, `board` (records in columns by their workflow status,
   with the workflow's buttons), `calendar` (by a date field), `dashboard` (count / sum / by_state widgets).
   Give each the roles that use it and the story keys it serves. Every MUST story needs a screen.
3. Journeys (`ux_journeys_define`): the main path of each persona through the screens, step by step.
4. Design system (`ux_design_system_set`): the brand colour (adjusted to meet WCAG AA automatically), font,
   corner radius, density and light/dark mode.
5. `ux_review`: fix every error (a screen a role cannot use, a form missing a required field, a journey
   through a screen the persona may not open). Show the user docs/ux/wireframes.html and agree the screens.
6. After `frontend_generate` and `frontend_install`, run `ux_audit` (axe-core WCAG 2.1 AA in Chromium, one
   screenshot per screen in docs/ux/screenshots) and fix every serious or critical finding.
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
   `ux_review` must have no errors either (the design gate checks it for projects with a frontend).
4. `architecture_document` to write docs/architecture/README.md and docs/security/threat-model.md.
5. Make sure a sprint is planned (`plan_sprint` prompt), then `lifecycle_gates` for design -> implementation.
   If it passes and the user agrees, `lifecycle_advance` to 'implementation'.
{_CONFIRM_RULE}
"""

    # ---- implementation and testing ------------------------------------------------------------------
    @server.prompt(name="refine_backlog", title="Refine the backlog")
    def refine_backlog(project: str) -> str:
        """Groom the backlog: split, clarify, estimate and order stories until the next sprint is ready."""
        return f"""Refine the backlog of project `{project}`.

1. Read `sdlc://projects/{project}/backlog` and `sdlc://projects/{project}/traceability`.
2. For each story that is not 'ready' (highest priority first):
   - Split stories over 8 points into smaller vertical slices (`story_create`, then `story_update` the
     original); every slice must still deliver something a user can see or test.
   - Make acceptance criteria testable Gherkin; add the error cases that are missing.
   - Re-estimate with `estimate_assist` as an anchor and agree the points with the user.
   - Add missing tasks (`task_create`) and link requirement_keys.
3. Ask the user for the order of the top stories; record it with `story_update`.
4. Move stories that meet the Definition of Ready to 'ready'. Report what still blocks the rest.
5. Stories the user no longer wants: ask before closing them, and record their reason.
{_CONFIRM_RULE}
"""

    @server.prompt(name="implement_story", title="Implement a user story")
    def implement_story(project: str, story_key: str) -> str:
        """Branch -> code -> tests -> lint -> commit -> PR for one story, following the Definition of Done."""
        return f"""Implement story {story_key} of project `{project}`.

1. `story_get` for the statement, acceptance criteria and tasks. If it is not 'ready', stop and use
   `refine_backlog` first. Read `sdlc://standards/definition-of-done` and `sdlc://standards/git-workflow`.
2. `story_update` status 'in_progress'; `branch_create` with a feature branch named after the story.
3. Design changes first: new fields or entities with `data_model_define`, endpoints with `api_design` /
   `api_crud_design`. Then regenerate (`backend_generate`, `frontend_generate`) or extend
   (`backend_add_resource`, `frontend_add_page`). Write custom logic in the service layer, never inside
   generated regions.
4. Schema changes: `db_migration_create`, then `db_migration_review`; resolve every destructive-change
   warning with the user before going on.
5. Tests: `test_cases_from_story` for acceptance-test stubs, implement them, then `backend_test` and
   `frontend_test` (and `frontend_e2e` for user-facing flows) until green.
6. Quality: `quality_format`, `quality_lint`, `quality_typecheck`; fix what they report.
7. `git_diff` to review the change yourself, then `commit` (Conventional Commits, referencing {story_key}),
   and `pr_create`. Mark tasks done with `task_update`.
8. `story_update` status 'done' only when every Definition-of-Done check passes; fix the gaps it reports
   instead of forcing.
{_CONFIRM_RULE}
"""

    @server.prompt(name="code_review", title="Review a change")
    def code_review_prompt(project: str, base: str = "main") -> str:
        """Review the current branch against the base branch with the review checklist and the scanners."""
        return f"""Review the changes of project `{project}` against `{base}`.

1. Read `sdlc://standards/code-review-checklist`.
2. `git_diff` against {base} to see the change, and `code_review` for the automated findings
   (complexity, missing tests, risky patterns, generated regions edited by hand).
3. `sast_scan` and `secret_scan` on the branch; `db_migration_review` if migrations changed.
4. Check the change against the story's acceptance criteria (`story_get`): is each one covered by a test?
5. Report findings grouped as: must fix (bugs, security, data loss), should fix (design, tests),
   nits. Quote file and line for each. Do not rewrite the code unless the user asks you to.
6. Approving a pull request is the user's decision; give a recommendation, not an approval.
{_CONFIRM_RULE}
"""

    @server.prompt(name="write_tests", title="Write and run tests")
    def write_tests(project: str, story_key: str = "") -> str:
        """Fill test gaps: acceptance tests from stories; unit, API and e2e tests, to the coverage target."""
        scope = f"Story {story_key} only." if story_key else "All stories in the current sprint."
        return f"""Write tests for project `{project}`. {scope}

1. `test_plan_generate` for the test strategy and the coverage target, and `test_report` for the current
   state (failures, coverage, flaky candidates).
2. For each story, turn every Given/When/Then criterion into an executable scenario with
   `acceptance_define`: Given = sign in as a role ({{"as": "customer"}}) and create the data you need with
   requests (save ids with "save"); When = the request or UI action; Then = the status, response fields
   ({{"json": ...}}) or visible text. Prove the rules too: the wrong role gets 403, bad input 422. Then
   `acceptance_run`; the release gate needs every MUST story passing.
3. Add unit tests for service logic and edge cases (validation, permissions, empty and maximum inputs),
   API tests for status codes and error bodies, and e2e tests for the main user journeys.
4. Run `test_run` (or `backend_test` / `frontend_test` / `frontend_e2e`). For each real failure,
   fix the code or the test; for a product bug, `defect_from_test_failure`.
5. Repeat until green and coverage meets the policy, then `test_report` and summarise.
{_CONFIRM_RULE}
"""

    @server.prompt(name="triage_defect", title="Triage a defect")
    def triage_defect(project: str, defect_key: str = "") -> str:
        """Reproduce, classify and route a defect using the severity matrix."""
        target = f"defect {defect_key}" if defect_key else "every open, untriaged defect (`defect_list`)"
        return f"""Triage {target} in project `{project}`.

1. Read `sdlc://standards/severity-matrix`.
2. Reproduce it: steps, expected vs actual, environment and version (`env_logs`, `test_report`).
   If it cannot be reproduced, say so and ask the reporter for details instead of guessing.
3. Set severity (S1-S4, by user impact) and priority (by urgency) with `defect_update`; link the story or
   requirement it breaks.
4. S1 in production: open an incident (`incident_response` prompt). S1/S2 block the
   implementation -> testing gate.
5. Propose the fix: a story in the current sprint, the backlog, or a hotfix (`hotfix_start`).
   The user decides.
{_CONFIRM_RULE}
"""

    @server.prompt(name="security_review", title="Run a security review")
    def security_review_prompt(project: str) -> str:
        """Run every scanner, triage the findings and check the OWASP ASVS controls."""
        return f"""Run a security review of project `{project}`.

1. Read `sdlc://projects/{project}/threats` and `sdlc://projects/{project}/security/findings`.
2. Run the scanners: `sast_scan`, `dependency_audit`, `secret_scan`, `container_scan` (after images are
   built), `sbom_generate`, `license_report`; on a running environment also `dast_scan` and
   `security_headers_check`.
3. `findings_list` by severity. For each critical/high finding: fix it, or explain why it does not apply.
   A false positive or an accepted risk is the user's decision; record it with `finding_triage` and the
   user's reason.
4. `owasp_asvs_checklist`: go through the controls with the user and note the gaps.
5. Check that every threat with score >= 12 has a mitigation that is actually in the code (`threat_list`).
6. Summarise: what was fixed, what is accepted (and by whom), and what remains.
{_CONFIRM_RULE}
"""

    # ---- release and operations ----------------------------------------------------------------------
    @server.prompt(name="plan_release", title="Plan a release")
    def plan_release(project: str) -> str:
        """Decide the version and scope, cut a release candidate and prepare the notes."""
        return f"""Plan the next release of project `{project}`.

1. `release_list` for history and `sdlc://projects/{project}/status` for the phase and open items.
2. `version_bump` (kind 'auto' reads Conventional Commits); confirm the version with the user.
3. Agree the scope: done stories since the last release, fixed defects, and known issues (open S3/S4).
4. `release_create`, then `release_candidate` to build and record the images.
5. `release_notes` for users and for operators; review them with the user.
6. Deploy the candidate to staging (`deploy`), then follow `release_readiness_review`.
{_CONFIRM_RULE}
"""

    @server.prompt(name="release_readiness_review", title="Release readiness review")
    def release_readiness_review(project: str, version: str) -> str:
        """Check the staging -> release gate with real evidence before anyone approves the release."""
        return f"""Check whether release {version} of project `{project}` is ready.

1. Read `sdlc://projects/{project}/releases/{version}` and `sdlc://projects/{project}/environments/staging`.
2. Evidence on staging: `env_health`, `smoke_test`, `perf_test` against the NFR targets, `dast_scan` with
   no high findings, `sdlc://projects/{project}/tests/latest` green, `findings_list` with nothing open
   at or above the policy threshold.
3. `uat_checklist`: UAT sign-off is the client's; ask the user who signed off and when.
4. `lifecycle_gates` for staging -> release; list every failing check with what fixes it.
5. Present a go / no-go summary. Approving the release (`release_approve`) and publishing it
   (`release_publish`) are the user's decisions: show them the evidence and wait.
6. After publish: `promote` to prod (confirmation required), `env_health` and `smoke_test` on prod,
   and roll back (`rollback`) if they fail.
{_CONFIRM_RULE}
"""

    @server.prompt(name="incident_response", title="Respond to an incident")
    def incident_response(project: str, symptom: str, env: str = "prod") -> str:
        """Open an incident, mitigate first, find the cause, then fix and follow up."""
        return f"""Respond to an incident in project `{project}` ({env}): "{symptom}".

1. `incident_open` with a severity from `sdlc://standards/severity-matrix`; keep its timeline updated
   with `incident_update` at every step (what you saw, what you did, the time).
2. Assess: `env_health`, `env_logs`, `metrics_snapshot`, `deploy_history`. Did it start with a deploy?
3. Mitigate first, investigate later: if the last deploy is the likely cause, propose `rollback` (prod
   needs the user's confirmation). Scale, restart or disable a feature flag (`feature_flag_set`) only
   with the user's agreement.
4. When users are no longer affected, find the root cause in the logs and code. Fix it on a hotfix branch
   (`hotfix_start`), with a regression test, through the normal review and release flow; `hotfix_finish`
   merges it back into main.
5. `incident_resolve` with the cause and the fix, then the `write_postmortem` prompt.
{_CONFIRM_RULE}
"""

    @server.prompt(name="write_postmortem", title="Write a postmortem")
    def write_postmortem(project: str, incident_key: str) -> str:
        """A blameless postmortem with timeline, root cause and tracked follow-up actions."""
        return f"""Write the postmortem for incident {incident_key} in project `{project}`.

1. `incident_list` and the incident's timeline; `deploy_history` and `slo_report` for its impact.
2. `postmortem_generate` for the draft, then complete it with the user:
   - Summary and impact (users affected, duration, SLO budget used).
   - Timeline (detection, response, mitigation, resolution) with times.
   - Root cause and contributing factors: blameless, about systems and process, never people.
   - What went well, what went badly, where we were lucky.
3. Action items: each one specific, with an owner and a due date. Track them as stories or defects
   (`story_create` / `defect_create`) so they reach a sprint.
4. Share the document path with the user.
{_CONFIRM_RULE}
"""

    @server.prompt(name="client_handover", title="Hand the application over to the client")
    def client_handover(project: str, version: str = "") -> str:
        """Prepare and check the handover package: docs, runbooks, credentials process, support terms."""
        which = f"release {version}" if version else "the latest published release"
        return f"""Prepare the client handover of project `{project}` for {which}.

1. Check the release -> maintenance gate (`lifecycle_gates`): prod healthy, monitoring and backups
   configured. Fix gaps first (`observability_up`, `backup_schedule`, `dr_drill`).
2. Documentation: `docs_generate` (user manual, runbook, operations guide), `api_docs_publish`,
   `docs_site_build`, and `training_material` for the client's users and administrators.
3. `compliance_checklist` and `maintenance_report`: open risks, dependencies to update, known issues.
4. `handover_package`: review its contents with the user. Secrets are never put in the package; agree with
   the user how credentials are handed over (their vault or a secure channel).
5. Agree the support terms with the user (contacts, response times, warranty period) and add them.
6. When the client accepts, and only then, `lifecycle_advance` to 'maintenance'.
{_CONFIRM_RULE}
"""
