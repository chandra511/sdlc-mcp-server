# Playbook: release

1. **Scope and version.** `plan_release`: `version_bump` (auto from Conventional Commits), `release_create`,
   `release_candidate`, `release_notes`.
2. **Staging.** `deploy` the candidate to staging; migrations run automatically, then the smoke test.
3. **Evidence.** `release_readiness_review`: health, smoke, perf against NFR targets, DAST, latest tests
   (`sdlc://projects/{slug}/tests/latest`), open findings (`sdlc://projects/{slug}/security/findings`),
   UAT sign-off, and `lifecycle_gates` staging -> release.
4. **Approve.** The user approves (`release_approve` records who and why). Never approve on their behalf.
5. **Publish.** `release_publish` tags, writes notes and records artifacts (confirmation required).
6. **Production.** `promote` to prod (confirmation required; blue-green or canary per `cd_strategy_set`),
   then `env_health` and `smoke_test`. On failure: `rollback`.
7. **After.** `slo_report` over the next day, `release_list` to confirm the status, docs and handover
   updated if the client needs them.
