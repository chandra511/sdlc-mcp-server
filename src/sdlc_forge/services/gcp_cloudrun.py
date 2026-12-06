"""The ``gcp-cloudrun`` provider: Google Cloud Run through the official ``gcloud`` CLI.

Cloud Run's API is Knative Serving's, so services are declared exactly like the ``knative`` provider's: a
``serving.knative.dev/v1`` Service per component with a named revision and 100% of the traffic pinned to it,
applied with ``gcloud run services replace``. Rolling back to a version whose revisions still exist is
``gcloud run services update-traffic`` - no new revision, no migration.

What it needs (created once by you, then named with ``env_gcp_cloudrun_configure``): a project with the Cloud
Run, Artifact Registry and Secret Manager APIs enabled, a Cloud SQL for PostgreSQL instance (``db_host``
``/cloudsql/PROJECT:REGION:INSTANCE`` uses the built-in Cloud SQL connector; a private IP needs
``vpc_connector``), a service account for the services that can read the app's secrets, connect to Cloud SQL
and write to the backup bucket, and a Cloud Storage bucket for backups. Log in with ``gcloud auth login``; the
provider never handles credentials.

Per deploy: images go to Artifact Registry ``<region>-docker.pkg.dev/<project>/<repository>`` (repository
created on first use; Docker authenticates through ``gcloud auth configure-docker``); every secret becomes a
Secret Manager secret ``<project>-<env>-<key>`` (value sent on stdin, a new version only when it changed);
the migration runs as a Cloud Run job and must succeed; then the backend and the frontend services are
replaced. The frontend's nginx config (upstream: the backend's HTTPS URL) is mounted from a secret too.

Backups: a Cloud Run job (``google-cloud-cli:alpine`` + ``postgresql16-client``) runs pg_dump through the
connector and copies the dump to ``gs://<backup_bucket>/sdlc-forge/<project>/``; this machine downloads it
with
``gcloud storage cp`` and removes the object."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.services import cloud, packs

DBTOOL_IMAGE = "gcr.io/google.com/cloudsdktool/google-cloud-cli:alpine"
DBTOOL = cloud.dbtool_script(
    setup="apk add --no-cache postgresql16-client >/dev/null",
    upload='gcloud storage cp "$f" "gs://$SDLC_BUCKET/$SDLC_KEY" --quiet',
    download='gcloud storage cp "gs://$SDLC_BUCKET/$SDLC_KEY" "$f" --quiet',
)
_PORTS = {"backend": 8000, "frontend": 8080}


def validate(
    *,
    project_id: str,
    region: str,
    repository: str,
    db_host: str,
    backup_bucket: str | None,
    service_account: str | None,
    vpc_connector: str | None,
    allow_unauthenticated: bool,
    cpu: str,
    memory: str,
    min_instances: int,
    max_instances: int,
) -> dict[str, Any]:
    if cpu not in ("1", "2", "4") or memory not in ("512Mi", "1Gi", "2Gi", "4Gi", "8Gi"):
        raise SDLCError("cpu is 1, 2 or 4 and memory 512Mi, 1Gi, 2Gi, 4Gi or 8Gi")
    if not 0 <= min_instances <= 10 or not 1 <= max_instances <= 100 or min_instances > max_instances:
        raise SDLCError("min_instances is 0-10 (0 = scale to zero), max_instances 1-100 and >= min_instances")
    return {
        "project_id": cloud.plain_value("project_id", project_id, pattern=r"[a-z][a-z0-9-]{4,28}[a-z0-9]"),
        "region": cloud.plain_value("region", region, pattern=r"[a-z]+-[a-z]+\d"),
        "repository": cloud.plain_value("repository", repository, pattern=r"[a-z][a-z0-9-]{0,62}"),
        "db_host": cloud.db_host(db_host),
        "backup_bucket": cloud.plain_value(
            "backup_bucket", backup_bucket, required=False, pattern=r"[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]"
        )
        or None,
        "service_account": cloud.plain_value(
            "service_account",
            service_account,
            required=False,
            pattern=r"[a-z][a-z0-9-]{4,29}@[a-z0-9.-]+\.iam\.gserviceaccount\.com",
        )
        or None,
        "vpc_connector": cloud.plain_value(
            "vpc_connector", vpc_connector, required=False, pattern=r"[A-Za-z0-9/_-]{1,300}"
        )
        or None,
        "allow_unauthenticated": bool(allow_unauthenticated),
        "cpu": cpu,
        "memory": memory,
        "min_instances": min_instances,
        "max_instances": max_instances,
    }


class CloudRunProvider(cloud.CloudProvider):
    # a new named revision beside the old one; traffic is pinned to it once it is ready
    strategies = ("blue-green",)
    name = "gcp-cloudrun"
    cli = "gcloud"
    key = "gcp-cloudrun"
    configure_tool = "env_gcp_cloudrun_configure"

    def _p(self) -> list[str]:
        return ["--project", self.cfg["project_id"]]

    def _rp(self) -> list[str]:
        return ["--region", self.cfg["region"], "--project", self.cfg["project_id"]]

    def _registry_host(self) -> str:
        cfg = self.cfg
        return f"{cfg['region']}-docker.pkg.dev/{cfg['project_id']}/{cfg['repository']}"

    async def check(self) -> dict[str, Any]:
        cfg = self.cfg
        proj = await self.run_json(
            "projects",
            "describe",
            cfg["project_id"],
            "--format",
            "json",
            what="gcloud projects describe (is the CLI logged in, with access to the project?)",
        )
        return {
            "target": f"gcp-cloudrun {cfg['project_id']}/{cfg['region']}",
            "project_number": proj.get("projectNumber"),
        }

    async def registry(self) -> str:
        cfg = self.cfg
        found = await self.run(
            "artifacts",
            "repositories",
            "describe",
            cfg["repository"],
            "--location",
            cfg["region"],
            *self._p(),
            "--format",
            "json",
        )
        if not found.ok:
            if "NOT_FOUND" not in (found.stderr + found.stdout):
                raise SDLCError(f"describing Artifact Registry repository failed: {cloud.err(found)}")
            await self.run_json(
                "artifacts",
                "repositories",
                "create",
                cfg["repository"],
                "--repository-format",
                "docker",
                "--location",
                cfg["region"],
                *self._p(),
                "--format",
                "json",
                what="creating the Artifact Registry repository",
                confirmed=True,
                timeout=300,
            )
        login = await self.run(
            "auth", "configure-docker", f"{cfg['region']}-docker.pkg.dev", "--quiet", confirmed=True
        )
        if not login.ok:
            raise SDLCError(f"gcloud auth configure-docker failed: {cloud.err(login)}")
        return self._registry_host()

    def image(self, component: str, version: str) -> str:
        return f"{self._registry_host()}/{self.project.slug}-{component}:{version}"

    # -- secrets -----------------------------------------------------------------------------------------
    def secret_id(self, key: str) -> str:
        return f"{self.names()['base']}-{cloud.slugify(key, 60)}"

    def _digest(self, key: str, value: str) -> str:
        blob = f"{self.project.id}|{self.env.id}|{key}|{value}".encode()
        return hashlib.sha256(blob).hexdigest()[:16]

    async def _store_secret(self, key: str, value: str) -> str:
        sid, digest = self.secret_id(key), self._digest(key, value)
        found = await self.run("secrets", "describe", sid, *self._p(), "--format", "json")
        if not found.ok:
            if "NOT_FOUND" not in (found.stderr + found.stdout):
                raise SDLCError(f"describing secret {sid} failed: {cloud.err(found)}")
            res = await self.run(
                "secrets",
                "create",
                sid,
                "--replication-policy",
                "automatic",
                "--data-file",
                "-",
                "--labels",
                f"sdlc-forge={self.project.slug},sdlc-sha={digest}",
                *self._p(),
                stdin=value.encode(),
                confirmed=True,
            )
            if not res.ok:
                raise SDLCError(f"creating secret {sid} failed: {cloud.err(res)}")
            return sid
        if (json.loads(found.stdout or "{}").get("labels") or {}).get("sdlc-sha") == digest:
            return sid  # unchanged: no new version
        res = await self.run(
            "secrets",
            "versions",
            "add",
            sid,
            "--data-file",
            "-",
            *self._p(),
            stdin=value.encode(),
            confirmed=True,
        )
        if res.ok:
            res = await self.run(
                "secrets", "update", sid, "--update-labels", f"sdlc-sha={digest}", *self._p(), confirmed=True
            )
        if not res.ok:
            raise SDLCError(f"updating secret {sid} failed: {cloud.err(res)}")
        return sid

    async def _store_secrets(self, secrets: dict[str, str]) -> dict[str, str]:
        return {k: await self._store_secret(k, v) for k, v in secrets.items()}

    # -- specs -------------------------------------------------------------------------------------------
    def _env(
        self, values: dict[str, str], secret_ids: dict[str, str], keys: list[str] | None = None
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for k in sorted(keys or values):
            if k in secret_ids:
                out.append(
                    {"name": k, "valueFrom": {"secretKeyRef": {"name": secret_ids[k], "key": "latest"}}}
                )
            elif not cloud.is_secret(k) and k in values:
                out.append({"name": k, "value": values[k]})
        return out

    def _annotations(self) -> dict[str, str]:
        cfg = self.cfg
        out = {"run.googleapis.com/execution-environment": "gen2"}
        if cfg["db_host"].startswith("/cloudsql/"):
            out["run.googleapis.com/cloudsql-instances"] = cfg["db_host"].removeprefix("/cloudsql/")
        if cfg.get("vpc_connector"):
            out["run.googleapis.com/vpc-access-connector"] = cfg["vpc_connector"]
            out["run.googleapis.com/vpc-access-egress"] = "private-ranges-only"
        return out

    def service_spec(
        self,
        comp: str,
        image: str,
        values: dict[str, str],
        secret_ids: dict[str, str],
        revision: str,
        nginx_secret: str | None,
    ) -> dict[str, Any]:
        cfg = self.cfg
        backend = comp == "backend"
        container: dict[str, Any] = {
            "image": image,
            "ports": [{"name": "http1", "containerPort": _PORTS[comp]}],
            "resources": {"limits": {"cpu": cfg["cpu"], "memory": cfg["memory"]}},
            "startupProbe": {
                "httpGet": {"path": "/readyz" if backend else "/"},
                "periodSeconds": 5,
                "failureThreshold": 24,
            },
            "livenessProbe": {"httpGet": {"path": "/healthz" if backend else "/"}, "periodSeconds": 15},
        }
        spec: dict[str, Any] = {"containerConcurrency": 80, "timeoutSeconds": 300, "containers": [container]}
        if backend:
            container["env"] = self._env(values, secret_ids)
        elif nginx_secret:
            container["volumeMounts"] = [{"name": "nginx", "mountPath": "/etc/nginx/conf.d"}]
            spec["volumes"] = [
                {
                    "name": "nginx",
                    "secret": {
                        "secretName": nginx_secret,
                        "items": [{"key": "latest", "path": "default.conf"}],
                    },
                }
            ]
        if cfg.get("service_account"):
            spec["serviceAccountName"] = cfg["service_account"]
        return {
            "apiVersion": "serving.knative.dev/v1",
            "kind": "Service",
            "metadata": {
                "name": self.names()[comp],
                "labels": {"cloud.googleapis.com/location": cfg["region"], "sdlc-forge": self.project.slug},
                "annotations": {"run.googleapis.com/ingress": "all"},
            },
            "spec": {
                "template": {
                    "metadata": {
                        "name": revision,
                        "annotations": {
                            "autoscaling.knative.dev/minScale": str(cfg["min_instances"]),
                            "autoscaling.knative.dev/maxScale": str(cfg["max_instances"]),
                            **self._annotations(),
                        },
                    },
                    "spec": spec,
                },
                "traffic": [{"revisionName": revision, "percent": 100}],
            },
        }

    def job_spec(
        self,
        name: str,
        image: str,
        values: dict[str, str],
        secret_ids: dict[str, str],
        command: list[str],
        keys: list[str] | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        cfg = self.cfg
        env = self._env(values, secret_ids, keys) + [
            {"name": k, "value": v} for k, v in (extra_env or {}).items()
        ]
        task: dict[str, Any] = {
            "maxRetries": 0,
            "timeoutSeconds": 1800,
            "containers": [
                {
                    "image": image,
                    "command": command[:1],
                    "args": command[1:],
                    "env": env,
                    "resources": {"limits": {"cpu": cfg["cpu"], "memory": cfg["memory"]}},
                }
            ],
        }
        if cfg.get("service_account"):
            task["serviceAccountName"] = cfg["service_account"]
        return {
            "apiVersion": "run.googleapis.com/v1",
            "kind": "Job",
            "metadata": {"name": name, "labels": {"cloud.googleapis.com/location": cfg["region"]}},
            "spec": {
                "template": {
                    "metadata": {"annotations": self._annotations()},
                    "spec": {"parallelism": 1, "taskCount": 1, "template": {"spec": task}},
                }
            },
        }

    async def run_job(self, spec: dict[str, Any], env: dict[str, str] | None = None) -> dict[str, Any]:
        name = spec["metadata"]["name"]
        with self.spec_file(f"{name}.yaml", yaml.safe_dump(spec, sort_keys=False)) as path:
            res = await self.run(
                "run", "jobs", "replace", path, *self._rp(), "--format", "json", confirmed=True, timeout=600
            )
        if not res.ok:
            return {"ok": False, "error": f"creating job {name} failed: {cloud.err(res)}"}
        args = ["run", "jobs", "execute", name, *self._rp(), "--wait", "--format", "json"]
        if env:
            args += ["--update-env-vars", ",".join(f"{k}={v}" for k, v in env.items())]
        ran = await self.run(*args, confirmed=True, timeout=1900)
        execution = ""
        if ran.ok:
            try:
                execution = str((json.loads(ran.stdout or "{}").get("metadata") or {}).get("name") or "")
            except json.JSONDecodeError:
                execution = ""
        return {"ok": ran.ok, "id": execution, **({} if ran.ok else {"error": cloud.err(ran)})}

    async def _describe(self, comp: str) -> dict[str, Any] | None:
        res = await self.run(
            "run", "services", "describe", self.names()[comp], *self._rp(), "--format", "json"
        )
        if not res.ok:
            return None
        found: dict[str, Any] = json.loads(res.stdout or "{}")
        return found

    async def _revision_ready(self, revision: str) -> bool:
        res = await self.run("run", "revisions", "describe", revision, *self._rp(), "--format", "json")
        if not res.ok:
            return False
        conds = (json.loads(res.stdout or "{}").get("status") or {}).get("conditions") or []
        return any(c.get("type") == "Ready" and c.get("status") == "True" for c in conds)

    async def up(self, version: str) -> dict[str, Any]:
        target = await self.check()
        values = self.values(version)
        names = self.names()
        comps = cloud.components(self.project)
        fingerprint = cloud.config_hash(version, values, self.cfg)
        suffix = cloud.revision_suffix(version, fingerprint)
        revisions = {c: f"{names[c]}-{suffix}" for c in comps}
        ready = [await self._revision_ready(r) for r in revisions.values()]
        switched = all(ready)
        if switched:
            for comp, rev in revisions.items():
                res = await self.run(
                    "run",
                    "services",
                    "update-traffic",
                    names[comp],
                    "--to-revisions",
                    f"{rev}=100",
                    *self._rp(),
                    "--format",
                    "json",
                    confirmed=True,
                    timeout=600,
                )
                if not res.ok:
                    return {
                        "healthy": False,
                        "reason": f"moving traffic to {rev} failed: {cloud.err(res)}",
                        "services": await self.status(),
                    }
        else:
            secret_ids = await self._store_secrets(self.secret(values))
            migrate = packs.backend_pack(self.project).container_migrate
            job = await self.run_job(
                self.job_spec(
                    names["migrate"], self.image("backend", version), values, secret_ids, list(migrate)
                )
            )
            if not job["ok"]:
                return {
                    "healthy": False,
                    "reason": f"migration job failed: {job.get('error')}",
                    "services": await self.status(),
                }
            nginx_secret: str | None = None
            for comp in comps:  # backend first: the frontend's nginx needs its URL
                if comp == "frontend":
                    backend_url = ((await self._describe("backend")) or {}).get("status", {}).get("url", "")
                    host = urlparse(backend_url).hostname or ""
                    conf = cloud.frontend_proxy_conf(
                        self.workspace, self.project, f"https://{host}", host, tls=True
                    )
                    if conf is not None and host:
                        nginx_secret = await self._store_secret("NGINX_CONF", conf)
                spec = self.service_spec(
                    comp, self.image(comp, version), values, secret_ids, revisions[comp], nginx_secret
                )
                with self.spec_file(f"{names[comp]}.yaml", yaml.safe_dump(spec, sort_keys=False)) as path:
                    res = await self.run(
                        "run",
                        "services",
                        "replace",
                        path,
                        *self._rp(),
                        "--format",
                        "json",
                        confirmed=True,
                        timeout=900,
                    )
                if not res.ok:
                    return {
                        "healthy": False,
                        "reason": f"deploying {comp} failed: {cloud.err(res)}",
                        "revisions": revisions,
                        "services": await self.status(),
                    }
                if self.cfg.get("allow_unauthenticated"):
                    await self.run(
                        "run",
                        "services",
                        "add-iam-policy-binding",
                        names[comp],
                        "--member",
                        "allUsers",
                        "--role",
                        "roles/run.invoker",
                        *self._rp(),
                        "--format",
                        "json",
                        confirmed=True,
                    )
        entry = await self._describe("frontend" if "frontend" in comps else "backend")
        url = ((entry or {}).get("status") or {}).get("url")
        if url:
            self.env.url = url
        healthy = await cloud.wait_http(self.env.url, 180)
        return {
            "healthy": healthy,
            "target": target["target"],
            "revisions": revisions,
            "switched_traffic": switched,
            "url": self.env.url,
            "services": await self.status(),
            **({} if healthy else {"reason": f"{self.env.url} did not answer /healthz"}),
        }

    async def status(self) -> list[dict[str, Any]]:
        out = []
        for comp in cloud.components(self.project):
            svc = await self._describe(comp)
            if svc is None:
                continue
            st = svc.get("status") or {}
            ready: dict[str, Any] = next(
                (c for c in st.get("conditions") or [] if c.get("type") == "Ready"), {}
            )
            out.append(
                {
                    "service": comp,
                    "state": "running" if ready.get("status") == "True" else "not ready",
                    "health": "healthy"
                    if ready.get("status") == "True"
                    else str(ready.get("reason") or "").lower(),
                    "url": st.get("url"),
                    "traffic": {t.get("revisionName"): t.get("percent") for t in st.get("traffic") or []},
                    "latest": st.get("latestCreatedRevisionName"),
                }
            )
        return out

    async def logs(self, service: str | None, lines: int) -> list[str]:
        out: list[str] = []
        for comp in [service] if service else cloud.components(self.project):
            res = await self.run(
                "run",
                "services",
                "logs",
                "read",
                self.names()[comp],
                *self._rp(),
                "--limit",
                str(min(lines, 1000)),
                timeout=120,
            )
            if res.ok:
                out += [f"{comp} | {line}" for line in res.stdout.splitlines()]
        return out[-lines:]

    async def down(self, *, remove_volumes: bool) -> dict[str, Any]:
        problems, deleted = [], []
        names = self.names()
        targets = [names[c] for c in cloud.components(self.project)]
        for name in targets:
            res = await self.run(
                "run", "services", "delete", name, *self._rp(), "--quiet", confirmed=True, timeout=600
            )
            if res.ok:
                deleted.append(name)
            elif "NOT_FOUND" not in (res.stderr + res.stdout) and "could not be found" not in res.stderr:
                problems.append(f"{name}: {cloud.err(res)}")
        if remove_volumes:
            for job in (names["migrate"], names["dbtool"]):
                await self.run(
                    "run", "jobs", "delete", job, *self._rp(), "--quiet", confirmed=True, timeout=300
                )
        return {
            "ok": not problems,
            "env": self.env.name,
            "deleted": deleted,
            "volumes_removed": False,
            "note": "Cloud Run has no stopped state, so the services were deleted; images, secrets and the "
            "Cloud SQL database are kept (the database is never deleted by SDLC Forge)",
            **({"errors": problems} if problems else {}),
        }

    # -- backup helper -------------------------------------------------------------------------------------
    async def run_dbtool(self, op: str, key: str) -> dict[str, Any]:
        values = self.values(self.project.version)
        secret_ids = {
            "POSTGRES_PASSWORD": await self._store_secret("POSTGRES_PASSWORD", values["POSTGRES_PASSWORD"])
        }
        spec = self.job_spec(
            self.names()["dbtool"],
            DBTOOL_IMAGE,
            values,
            {},
            ["sh", "-c", DBTOOL],
            keys=[k for k in values if k.startswith("PG")],
            extra_env={"SDLC_BUCKET": str(self.cfg["backup_bucket"])},
        )
        env = spec["spec"]["template"]["spec"]["template"]["spec"]["containers"][0]["env"]
        env.append(
            {
                "name": "PGPASSWORD",
                "valueFrom": {"secretKeyRef": {"name": secret_ids["POSTGRES_PASSWORD"], "key": "latest"}},
            }
        )
        return await self.run_job(spec, {"SDLC_OP": op, "SDLC_KEY": key})

    def _gs(self, key: str) -> str:
        return f"gs://{self.cfg['backup_bucket']}/{key}"

    async def download(self, key: str, dest: Path) -> Any:
        rel = dest.relative_to(self.root).as_posix()
        return await self.run(
            "storage", "cp", self._gs(key), rel, *self._p(), "--quiet", timeout=1800, confirmed=True
        )

    async def upload(self, src: Path, key: str) -> Any:
        rel = src.resolve().relative_to(self.root.resolve()).as_posix()
        return await self.run(
            "storage", "cp", rel, self._gs(key), *self._p(), "--quiet", timeout=1800, confirmed=True
        )

    async def delete_object(self, key: str) -> Any:
        return await self.run("storage", "rm", self._gs(key), *self._p(), "--quiet", confirmed=True)
