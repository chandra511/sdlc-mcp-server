# Playbook: new feature on a live application

1. **Capture it.** `requirement_add` (with acceptance criteria) or extend an existing requirement; then
   `write_user_stories` for the stories and tasks. Check `traceability_matrix`.
2. **Design the delta.** New fields/entities: `data_model_define`; endpoints: `api_design`. Record real
   trade-offs with `write_adr`. Update the threat model if the feature touches auth, payments or personal data.
3. **Plan it.** `refine_backlog` until the stories are ready, then `plan_sprint`.
4. **Build it.** `implement_story` for each story: branch, generate, migration + `db_migration_review`,
   tests, lint, commit, `pr_create`, `code_review`.
5. **Prove it.** `write_tests`, `security_review` on the change; the CI pipeline must be green.
6. **Ship it.** `plan_release` (usually a minor version), `deploy` to staging, `release_readiness_review`,
   then publish and `promote` to prod with the user's confirmation. Watch `env_health` and `slo_report`
   after the rollout; `rollback` if they degrade.
7. **Close it.** Stories 'done', `release_notes` for users, docs updated with `docs_generate`.
