# Playbook: hotfix

Use for a defect in production that cannot wait for the next release (usually S1/S2).

1. **Confirm and size it.** `triage_defect`; if users are affected now, run `incident_response` first and
   mitigate (often `rollback`) before fixing.
2. **Branch from the release.** `hotfix_start` creates the hotfix branch from the production tag and bumps
   the patch version.
3. **Fix with a test.** Write a regression test that fails first, then the smallest fix. `backend_test` /
   `frontend_test`, `quality_lint`, `quality_typecheck`, `code_review`.
4. **Release it.** `release_create` for the patch version, `release_candidate`, `deploy` to staging,
   `smoke_test`. A shortened `release_readiness_review` still needs the user's approval.
5. **Ship it.** `release_publish` and `promote` to prod (both need the user's confirmation), then
   `env_health` and `smoke_test` on prod.
6. **Merge back.** Merge the hotfix branch into main so the fix is not lost; `defect_update` to 'closed'.
7. **Learn.** `write_postmortem` if there was an incident.
