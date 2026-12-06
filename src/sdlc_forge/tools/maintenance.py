"""Ops toolset (Phase 8): observability, SLOs, incidents, scheduled backups, DR drills, maintenance."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from sdlc_forge.services import ops
from sdlc_forge.services.common import get_project

if TYPE_CHECKING:
    from sdlc_forge.app import App


def register(app: App) -> None:
    ts = app.toolsets
    vault = app.vault

    def _p(slug: str, *, archived: bool = False) -> Any:
        with app.db.session() as s:
            return get_project(s, slug, allow_archived=archived)

    # ---- observability ----------------------------------------------------------------------------
    @ts.tool("ops", title="Set up monitoring", idempotent=True)
    def observability_setup(project: str, env: str = "staging") -> dict[str, Any]:
        """Generate Prometheus (scraping the backend's /metrics, with error-rate, down and SLO burn-rate alert
        rules) and Grafana (provisioned datasource and a RED dashboard) for a compose environment, plus a
        generated Grafana admin password stored as a secret. Start it with observability_up."""
        with app.db.session() as s:
            return ops.observability_setup(s, vault, app.workspace, get_project(s, project), env)

    @ts.tool("ops", title="Start monitoring")
    async def observability_up(project: str, env: str = "staging") -> dict[str, Any]:
        """Start Prometheus and Grafana next to a running environment (they join its network). Returns the
        local URLs."""
        with app.db.session() as s:
            return await ops.stack(
                s, vault, app.workspace, app.runner, get_project(s, project), env, "observability", "up"
            )

    @ts.tool("ops", title="Stop monitoring")
    async def observability_down(project: str, env: str = "staging") -> dict[str, Any]:
        """Stop an environment's Prometheus and Grafana (their stored data is kept)."""
        with app.db.session() as s:
            return await ops.stack(
                s, vault, app.workspace, app.runner, get_project(s, project), env, "observability", "down"
            )

    @ts.tool("ops", title="Live metrics", read_only=True)
    def metrics_snapshot(project: str, env: str = "staging", window: str = "5m") -> dict[str, Any]:
        """Request rate, 5xx ratio and p95 latency overall and per route over a window, whether the backend is
        up, and firing alerts, from the environment's Prometheus."""
        return ops.metrics_snapshot(app.workspace, _p(project, archived=True), env, window)

    # ---- alert delivery ---------------------------------------------------------------------------
    @ts.tool("ops", title="Add an alert receiver")
    async def alert_receiver_add(
        project: str,
        name: str,
        kind: Literal["webhook", "slack", "email"],
        env: str = "prod",
        url: str | None = None,
        channel: str | None = None,
        email_to: str | None = None,
        email_from: str | None = None,
        smarthost: str | None = None,
        username: str | None = None,
        password: str | None = None,
    ) -> dict[str, Any]:
        """Send an environment's alerts somewhere people see them: a webhook (url), Slack (incoming-webhook
        url + #channel) or e-mail (email_to, email_from, smarthost host:port, optional username/password).
        URLs and passwords are stored encrypted like secrets and never returned. Reloads a running
        Alertmanager. Only add destinations the user gave you."""
        with app.db.session() as s:
            return await ops.receiver_add(
                s,
                vault,
                app.workspace,
                app.runner,
                get_project(s, project),
                env,
                name=name,
                kind=kind,
                url=url,
                channel=channel,
                email_to=email_to,
                email_from=email_from,
                smarthost=smarthost,
                username=username,
                password=password,
            )

    @ts.tool("ops", title="List alert receivers", read_only=True, idempotent=True)
    def alert_receiver_list(project: str, env: str = "prod") -> list[dict[str, Any]]:
        """Where an environment's alerts go (kinds, channels, addresses; never URLs or passwords)."""
        return ops.receivers(app.workspace, _p(project, archived=True), env)

    @ts.tool("ops", title="Remove an alert receiver", destructive=True)
    async def alert_receiver_remove(project: str, name: str, env: str = "prod") -> dict[str, Any]:
        """Stop sending alerts to a receiver and delete its stored URL or password."""
        with app.db.session() as s:
            return await ops.receiver_remove(s, vault, app.workspace, get_project(s, project), env, name)

    @ts.tool("ops", title="Send a test alert", open_world=True)
    async def alert_test(project: str, env: str = "prod") -> dict[str, Any]:
        """Fire a clearly labelled test alert through the environment's Alertmanager to check delivery to the
        configured receivers."""
        return await ops.alert_test(app.workspace, _p(project, archived=True), env)

    # ---- SLOs -----------------------------------------------------------------------------------------
    @ts.tool("ops", title="Define an SLO", idempotent=True)
    def slo_define(
        project: str,
        name: str,
        kind: Literal["availability", "latency"],
        objective: float,
        threshold_ms: int | None = None,
        window_days: int = 30,
        route: str | None = None,
    ) -> dict[str, Any]:
        """Add or replace a service level objective: availability (share of non-5xx responses, e.g. 99.9) or
        latency (share of requests faster than threshold_ms, e.g. 95% under 250 ms), optionally for one route
        template such as /api/v1/orders. Without any, 99.5% availability and 95% under 500 ms apply. Derive
        them from the performance and availability NFRs."""
        return ops.slo_define(
            app.workspace,
            _p(project),
            name=name,
            kind=kind,
            objective=objective,
            threshold_ms=threshold_ms,
            window_days=window_days,
            route=route,
        )

    @ts.tool("ops", title="SLO and error budget report", read_only=True)
    def slo_report(project: str, env: str = "prod", window: str | None = None) -> dict[str, Any]:
        """Each SLO's actual level over its window (or the window given, e.g. 1h), whether it is met and how
        much error budget is left."""
        return ops.slo_report(app.workspace, _p(project, archived=True), env, window)

    # ---- incidents ------------------------------------------------------------------------------------
    @ts.tool("ops", title="Open an incident")
    def incident_open(
        project: str,
        title: str,
        severity: Literal["S1", "S2", "S3", "S4"],
        impact: str,
        env: str | None = "prod",
        commander: str | None = None,
    ) -> dict[str, Any]:
        """Declare an incident (S1 outage .. S4 minor) with its customer impact; it starts the timeline."""
        with app.db.session() as s:
            return ops.incident_open(
                s,
                get_project(s, project),
                title=title,
                severity=severity,
                impact=impact,
                environment=env,
                commander=commander,
            )

    @ts.tool("ops", title="Update an incident")
    def incident_update(
        project: str,
        key: str,
        note: str,
        status: Literal["open", "mitigated"] | None = None,
        severity: Literal["S1", "S2", "S3", "S4"] | None = None,
    ) -> dict[str, Any]:
        """Add a timeline entry (finding, action taken, client update) and optionally mark it mitigated or
        change its severity."""
        with app.db.session() as s:
            return ops.incident_update(s, get_project(s, project), key, note, status, severity)

    @ts.tool("ops", title="Resolve an incident")
    def incident_resolve(
        project: str, key: str, root_cause: str, resolution: str, actions: list[str] | None = None
    ) -> dict[str, Any]:
        """Close an incident with its root cause, how it was resolved and follow-up actions."""
        with app.db.session() as s:
            return ops.incident_resolve(
                s, get_project(s, project), key, root_cause, resolution, actions or []
            )

    @ts.tool("ops", title="List incidents", read_only=True, idempotent=True)
    def incident_list(
        project: str, status: Literal["open", "mitigated", "resolved"] | None = None
    ) -> list[dict[str, Any]]:
        """Incidents, newest first, with time to resolve."""
        with app.db.session() as s:
            return ops.incident_list(s, get_project(s, project, allow_archived=True), status)

    @ts.tool("ops", title="Write a postmortem")
    def postmortem_generate(project: str, key: str) -> dict[str, Any]:
        """Write docs/postmortems/<key>.md: a blameless postmortem from the incident's timeline, impact, root
        cause and actions, with sections for the team to complete."""
        with app.db.session() as s:
            return ops.postmortem(s, app.workspace, get_project(s, project), key)

    # ---- backups and disaster recovery ------------------------------------------------------------------
    @ts.tool("ops", title="Schedule backups", idempotent=True)
    def backup_schedule(
        project: str, env: str = "prod", interval_hours: int = 24, keep_days: int = 14
    ) -> dict[str, Any]:
        """Schedule a pg_dump of the environment database every interval_hours, deleting dumps older than
        keep_days. compose: a sidecar (deploy/compose.backup.yaml) writing into .sdlc/backups/; ssh-vm: the
        same sidecar on the host (dumps in its remote folder); k8s/knative: a CronJob writing to a
        PersistentVolumeClaim (interval_hours divides 24 or is whole days). With offsite_configure, dumps are
        also copied off-site when the target can reach the bucket. Start it with backup_up."""
        with app.db.session() as s:
            return ops.backup_schedule(
                s, app.workspace, get_project(s, project), env, interval_hours, keep_days
            )

    @ts.tool("ops", title="Start scheduled backups")
    async def backup_up(project: str, env: str = "prod") -> dict[str, Any]:
        """Start the scheduled backups next to a running environment (the sidecar, or the CronJob on
        Kubernetes), with a first dump straight away."""
        with app.db.session() as s:
            return await ops.stack(
                s, vault, app.workspace, app.runner, get_project(s, project), env, "backup", "up"
            )

    @ts.tool("ops", title="Stop scheduled backups")
    async def backup_down(project: str, env: str = "prod") -> dict[str, Any]:
        """Stop the scheduled backups (the sidecar, or the CronJob on Kubernetes). Existing dumps are kept."""
        with app.db.session() as s:
            return await ops.stack(
                s, vault, app.workspace, app.runner, get_project(s, project), env, "backup", "down"
            )

    @ts.tool("ops", title="Configure off-site backups", idempotent=True)
    async def offsite_configure(
        project: str,
        env: str = "prod",
        endpoint: str | None = None,
        bucket: str = "sdlc-forge-backups",
        access_key: str | None = None,
        secret_key: str | None = None,
        region: str = "us-east-1",
        prefix: str | None = None,
        keep_days: int = 30,
        server_image: str | None = None,
    ) -> dict[str, Any]:
        """Copy the environment's database backups to an S3-compatible bucket. Without endpoint, starts (once)
        a managed MinIO server in one container on this machine (API 127.0.0.1:19000, console :19001) with
        generated credentials. With endpoint (AWS S3, B2, R2, Wasabi, another MinIO, ...) give access_key and
        secret_key; they are stored encrypted as environment secrets. Every manual and pre-deploy backup is
        then copied to s3://bucket/prefix/env/, scheduled backups get an rclone sidecar (rerun
        backup_schedule), and off-site copies older than keep_days are deleted."""
        from sdlc_forge.services import offsite

        with app.db.session() as s:
            out = await offsite.configure(
                s,
                vault,
                app.workspace,
                app.runner,
                get_project(s, project),
                env,
                endpoint=endpoint,
                bucket=bucket,
                access_key=access_key,
                secret_key=secret_key,
                region=region,
                prefix=prefix,
                keep_days=keep_days,
                server_image=server_image,
            )
            p = get_project(s, project)
            if ops.load(app.workspace, p)["backups"].get(env):  # regenerate the sidecar with its companion
                b = ops.load(app.workspace, p)["backups"][env]
                ops.backup_schedule(s, app.workspace, p, env, b["interval_hours"], b["keep_days"])
                out["backup_schedule"] = "regenerated with the off-site companion; restart it with backup_up"
            return out

    @ts.tool("ops", title="List off-site backups", read_only=True)
    async def offsite_list(project: str, env: str = "prod") -> dict[str, Any]:
        """Backups of an environment in its off-site bucket, newest first."""
        from sdlc_forge.services import offsite

        with app.db.session() as s:
            return await offsite.listing(s, vault, app.workspace, app.runner, get_project(s, project), env)

    @ts.tool("ops", title="Copy backups off-site")
    async def offsite_push(project: str, env: str = "prod", backup: str | None = None) -> dict[str, Any]:
        """Copy the latest (or the given) local backup of an environment to its off-site bucket now, then
        apply the retention."""
        from sdlc_forge.core.errors import SDLCError
        from sdlc_forge.services import environments as envs
        from sdlc_forge.services import offsite

        with app.db.session() as s:
            p = get_project(s, project)
            found = ops._backups(app.workspace, p, env)
            if backup:
                found = [x for x in found if x.name == backup.rsplit("/", 1)[-1]]
            if not found:
                raise SDLCError(f"no local {env} backup to copy; run db_backup_env first")
            return await offsite.push(
                s, vault, app.workspace, app.runner, p, envs.get_env(s, p, env), found[0].name
            )

    @ts.tool("ops", title="Disaster-recovery drill")
    async def dr_drill(
        project: str,
        env: str = "prod",
        backup: str | None = None,
        source: Literal["local", "offsite"] = "local",
    ) -> dict[str, Any]:
        """Restore the latest (or the given) backup into a throw-away PostgreSQL container, verify the schema
        version and row counts (compared with the live database when it runs), measure RTO and RPO, then
        delete the container. The live environment is not touched. source="offsite" downloads the dump from
        the off-site bucket first (the case where this machine is lost)."""
        with app.db.session() as s:
            return await ops.dr_drill(
                s, app.workspace, app.runner, get_project(s, project), env, backup, source=source, vault=vault
            )

    # ---- maintenance --------------------------------------------------------------------------------------
    @ts.tool("ops", title="Check dependency updates", read_only=True)
    async def dependency_update_check(project: str) -> dict[str, Any]:
        """Outdated backend (pip) and frontend (npm) packages, classified as major, minor or patch."""
        return await ops.dependency_updates(app.workspace, app.runner, _p(project, archived=True))

    @ts.tool("ops", title="Write the maintenance report")
    async def maintenance_report(project: str, include_dependencies: bool = True) -> dict[str, Any]:
        """Write docs/maintenance/report-<date>.md: SLOs and error budgets, incidents, open defects and
        findings, backups and DR drills, and dependency updates."""
        with app.db.session() as s:
            return await ops.maintenance_report(
                s,
                app.workspace,
                app.runner,
                get_project(s, project),
                include_dependencies=include_dependencies,
            )
