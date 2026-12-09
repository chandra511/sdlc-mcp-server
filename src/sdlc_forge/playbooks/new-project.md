# Playbook: new project (idea -> first release)

Each step names the prompt that guides it and the gate that closes it.

| # | Step | Prompt | Main tools | Gate |
|---|---|---|---|---|
| 1 | Check the host | `getting_started` | `doctor`, `toolsets_list` | - |
| 2 | Kickoff: vision, stakeholders, risks | `kickoff_interview` | `project_create`, `stakeholder_add`, `risk_add` | inception -> requirements |
| 3 | Requirements and PRD | `write_prd` | `requirement_add`, `requirement_validate`, `requirements_approve`, `requirements_export` | requirements -> design |
| 4 | Backlog | `write_user_stories`, `refine_backlog` | `epic_create`, `story_create`, `task_create` | - |
| 5 | Architecture, data model, API | `design_architecture`, `write_adr`, `design_data_model`, `design_api` | `component_add`, `adr_create`, `data_model_define`, `api_crud_design` | - |
| 6 | Design review and first sprint | `design_review`, `plan_sprint` | `threat_model_generate`, `nfr_address`, `sprint_plan` | design -> implementation |
| 7 | Scaffold | - | `backend_scaffold`, `backend_add_auth`, `frontend_scaffold`, `git_init`, `forge_repo_create` | - |
| 8 | Build story by story | `implement_story`, `code_review`, `write_tests` | `branch_create`, `commit`, `pr_create` | implementation -> testing |
| 9 | Quality and security evidence | `security_review` | `test_run`, `sast_scan`, `dependency_audit`, `secret_scan` | testing -> staging |
| 10 | Pipeline and environments | - | `ci_generate`, `compose_generate`, `env_create`, `secrets_bootstrap` | - |
| 11 | Release | `plan_release`, `release_readiness_review` | `deploy`, `release_approve` (the user), `release_publish` | staging -> release |
| 12 | Handover | `client_handover` | `handover_package` | release -> maintenance |

Rules that apply throughout: approvals, gate overrides and prod changes are the user's decisions; check
`sdlc://projects/{slug}/gates` before advancing.
