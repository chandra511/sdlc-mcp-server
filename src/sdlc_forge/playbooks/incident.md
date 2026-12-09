# Playbook: incident

1. **Declare.** `incident_open` with a severity from `sdlc://standards/severity-matrix`. One person leads;
   every action goes into the timeline with `incident_update`.
2. **Assess (minutes).** `env_health`, `env_logs`, `metrics_snapshot`, `deploy_history`. What changed last?
3. **Mitigate before you diagnose.** Recent deploy -> `rollback` (prod: the user confirms). Bad feature ->
   `feature_flag_set` off. Data at risk -> `db_backup_env` before anything else touches it.
4. **Communicate.** Tell the user/stakeholders the impact and the next update time; keep updating.
5. **Resolve.** When users are no longer affected, find the root cause; fix it through `hotfix`.
   `incident_resolve` with cause and fix.
6. **Postmortem.** `write_postmortem` within a few days: blameless, with owned and dated actions tracked as
   stories or defects.
