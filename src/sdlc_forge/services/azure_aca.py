"""The ``azure-aca`` provider: Azure Container Apps through the official ``az`` CLI (``containerapp``
extension).

What it needs (created once by you, then named with ``env_azure_aca_configure``): a resource group, a
Container Apps environment, an Azure Container Registry, a user-assigned managed identity with ``AcrPull`` on
the registry and ``Storage Blob Data Contributor`` on the backup container, an Azure Database for PostgreSQL
flexible server reachable from the environment, and a storage account + blob container for backups. Log in
with ``az login``; the provider never handles credentials.

Per deploy:

* images are pushed to ``<registry>.azurecr.io`` after ``az acr login`` (Docker gets a token from the CLI);
* container apps ``<project>-<env>-backend`` / ``-frontend`` run in *multiple revision* mode: every deploy is
  a
  new revision ``<app>--v<version>-<fingerprint>``; settings are env vars, secrets are Container Apps secrets
  (sent in a YAML spec file that is deleted right after the CLI read it);
* the migration runs as a manual Container Apps job (backend image, the pack's migrate command) and must
  succeed before any revision is created;
* the backend has internal ingress only; the frontend's nginx config is mounted from a secret volume with the
  backend's in-environment name as upstream;
* health: revision provisioned and healthy, then ``/healthz`` on the public FQDN; then 100% of the traffic is
  pinned to the new revision.

Rollback to a version whose revisions still exist re-activates them and moves the traffic back: no new
revision, no migration. Backups: a manual job (``alpine`` + ``postgresql16-client``) runs pg_dump and puts the
dump
into the blob container with the managed identity's token; this machine downloads it with
``az storage blob download --auth-mode login`` and deletes the blob."""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any

import yaml

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.services import cloud, packs

DBTOOL_IMAGE = "docker.io/library/alpine:3.20"
_BLOB = '"https://$SDLC_ACCOUNT.blob.core.windows.net/$SDLC_CONTAINER/$SDLC_KEY"'
_AUTH = '-H "Authorization: Bearer $tok" -H "x-ms-version: 2023-11-03"'
DBTOOL = cloud.dbtool_script(
    setup="apk add --no-cache postgresql16-client curl jq >/dev/null\n"
    'tok=$(curl -fsS -H "X-IDENTITY-HEADER: $IDENTITY_HEADER" '
    '"$IDENTITY_ENDPOINT?api-version=2019-08-01&resource=https://storage.azure.com/'
    '&client_id=$AZURE_CLIENT_ID" '
    "| jq -r .access_token)",
    upload=f'curl -fsS -X PUT {_AUTH} -H "x-ms-blob-type: BlockBlob" --data-binary @"$f" {_BLOB}',
    download=f'curl -fsS {_AUTH} -o "$f" {_BLOB}',
)
_PORTS = {"backend": 8000, "frontend": 8080}
_IDENTITY = (
    r"/subscriptions/[0-9a-fA-F-]{36}/resource[gG]roups/[\w().-]{1,90}/providers/"
    r"Microsoft\.ManagedIdentity/userAssignedIdentities/[\w-]{3,128}"
)


def validate(
    *,
    resource_group: str,
    environment: str,
    registry: str,
    identity: str,
    db_host: str,
    backup_bucket: str | None,
    subscription: str | None,
    cpu: float,
    memory: str,
    min_replicas: int,
    max_replicas: int,
) -> dict[str, Any]:
    pairs = {
        0.25: "0.5Gi",
        0.5: "1Gi",
        0.75: "1.5Gi",
        1.0: "2Gi",
        1.25: "2.5Gi",
        1.5: "3Gi",
        1.75: "3.5Gi",
        2.0: "4Gi",
    }
    if pairs.get(cpu) != memory:
        raise SDLCError("cpu/memory is a Container Apps size such as 0.25/0.5Gi, 0.5/1Gi, 1.0/2Gi or 2.0/4Gi")
    if not 0 <= min_replicas <= 10 or not 1 <= max_replicas <= 30 or min_replicas > max_replicas:
        raise SDLCError("min_replicas is 0-10 (0 = scale to zero), max_replicas 1-30 and >= min_replicas")
    if backup_bucket:
        cloud.plain_value(
            "backup_bucket", backup_bucket, pattern=r"[a-z0-9]{3,24}/[a-z0-9](-?[a-z0-9]){2,62}"
        )
    return {
        "subscription": cloud.plain_value(
            "subscription", subscription, required=False, pattern=r"[0-9a-fA-F-]{36}"
        )
        or None,
        "resource_group": cloud.plain_value("resource_group", resource_group, pattern=r"[\w().-]{1,90}"),
        "environment": cloud.plain_value("environment", environment, pattern=r"[a-z][a-z0-9-]{1,58}[a-z0-9]"),
        "registry": cloud.plain_value("registry", registry, pattern=r"[a-zA-Z0-9]{5,50}").lower(),
        "identity": cloud.plain_value("identity", identity, pattern=_IDENTITY),
        "db_host": cloud.db_host(db_host),
        "backup_bucket": backup_bucket or None,
        "cpu": cpu,
        "memory": memory,
        "min_replicas": min_replicas,
        "max_replicas": max_replicas,
    }


def secret_name(key: str) -> str:
    """Container Apps secret names: lower-case letters, digits and dashes."""
    return re.sub(r"[^a-z0-9]+", "-", key.lower()).strip("-")


class AcaProvider(cloud.CloudProvider):
    # a new revision beside the old one (multiple revision mode); traffic moves once it is healthy
    strategies = ("blue-green",)
    name = "azure-aca"
    cli = "az"
    key = "azure-aca"
    configure_tool = "env_azure_aca_configure"
    _env: dict[str, Any] | None = None
    _client_id: str = ""

    def _g(self) -> list[str]:
        out = ["--resource-group", self.cfg["resource_group"]]
        if self.cfg.get("subscription"):
            out += ["--subscription", self.cfg["subscription"]]
        return out

    def _sub(self) -> list[str]:
        return ["--subscription", self.cfg["subscription"]] if self.cfg.get("subscription") else []

    async def check(self) -> dict[str, Any]:
        cfg = self.cfg
        account = await self.run_json(
            "account", "show", *self._sub(), "-o", "json", what="az account show (is the CLI logged in?)"
        )
        self._env = await self.run_json(
            "containerapp",
            "env",
            "show",
            "--name",
            cfg["environment"],
            *self._g(),
            "-o",
            "json",
            what=f"finding Container Apps environment {cfg['environment']}",
        )
        ident = await self.run_json(
            "identity", "show", "--ids", cfg["identity"], "-o", "json", what="finding the managed identity"
        )
        self._client_id = str(ident.get("clientId") or "")
        return {
            "target": f"azure-aca {cfg['resource_group']}/{cfg['environment']}",
            "subscription": account.get("id"),
            "location": self._env.get("location"),
        }

    async def registry(self) -> str:
        res = await self.run(
            "acr", "login", "--name", self.cfg["registry"], *self._sub(), confirmed=True, timeout=180
        )
        if not res.ok:
            raise SDLCError(f"az acr login failed: {cloud.err(res)}")
        return f"{self.cfg['registry']}.azurecr.io"

    def _env_id(self) -> str:
        assert self._env is not None
        return str(self._env["id"])

    def _domain(self) -> str:
        assert self._env is not None
        return str((self._env.get("properties") or {}).get("defaultDomain") or "")

    def _env_vars(self, values: dict[str, str], keys: list[str] | None = None) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for k in sorted(keys or values):
            if cloud.is_secret(k):
                out.append({"name": k, "secretRef": secret_name(k)})
            else:
                out.append({"name": k, "value": values[k]})
        return out

    def _common(
        self, values: dict[str, str] | None, extra_secrets: dict[str, str] | None = None
    ) -> dict[str, Any]:
        secrets = {secret_name(k): v for k, v in self.secret(values or {}).items()}
        secrets.update(extra_secrets or {})
        return {
            "registries": [
                {"server": f"{self.cfg['registry']}.azurecr.io", "identity": self.cfg["identity"]}
            ],
            "secrets": [{"name": k, "value": v} for k, v in sorted(secrets.items())],
        }

    def _identity(self) -> dict[str, Any]:
        return {"type": "UserAssigned", "userAssignedIdentities": {self.cfg["identity"]: {}}}

    def app_spec(
        self, comp: str, image: str, values: dict[str, str], suffix: str, nginx: str | None
    ) -> dict[str, Any]:
        cfg = self.cfg
        backend = comp == "backend"
        has_frontend = "frontend" in cloud.components(self.project)
        port = _PORTS[comp]
        container: dict[str, Any] = {
            "name": comp,
            "image": image,
            "resources": {"cpu": cfg["cpu"], "memory": cfg["memory"]},
            "probes": [
                {
                    "type": "Readiness",
                    "httpGet": {"path": "/readyz" if backend else "/", "port": port},
                    "periodSeconds": 5,
                },
                {
                    "type": "Liveness",
                    "httpGet": {"path": "/healthz" if backend else "/", "port": port},
                    "initialDelaySeconds": 10,
                    "periodSeconds": 15,
                },
            ],
            "volumeMounts": [{"volumeName": "tmp", "mountPath": "/tmp"}],  # noqa: S108 - an EmptyDir volume
        }
        volumes: list[dict[str, Any]] = [{"name": "tmp", "storageType": "EmptyDir"}]
        extra: dict[str, str] = {}
        if backend:
            container["env"] = self._env_vars(values)
        elif nginx is not None:
            extra["nginx-conf"] = nginx
            container["volumeMounts"].append({"volumeName": "nginx", "mountPath": "/etc/nginx/conf.d"})
            volumes.append(
                {
                    "name": "nginx",
                    "storageType": "Secret",
                    "secrets": [{"secretRef": "nginx-conf", "path": "default.conf"}],
                }
            )
        return {
            "location": (self._env or {}).get("location"),
            "identity": self._identity(),
            "properties": {
                "managedEnvironmentId": self._env_id(),
                "configuration": {
                    "activeRevisionsMode": "Multiple",
                    "ingress": {
                        # the backend is reachable only inside the environment when a frontend fronts it
                        "external": not (backend and has_frontend),
                        "targetPort": port,
                        "transport": "auto",
                        "allowInsecure": backend and has_frontend,
                        "traffic": [{"latestRevision": True, "weight": 100}],
                    },
                    **self._common(values if backend else None, extra),
                },
                "template": {
                    "revisionSuffix": suffix,
                    "containers": [container],
                    "volumes": volumes,
                    "scale": {"minReplicas": cfg["min_replicas"], "maxReplicas": cfg["max_replicas"]},
                },
            },
        }

    def job_spec(
        self, image: str, values: dict[str, str], command: list[str], env: dict[str, str], keys: list[str]
    ) -> dict[str, Any]:
        container = {
            "name": "job",
            "image": image,
            "command": command,
            "env": [*self._env_vars(values, keys), *({"name": k, "value": v} for k, v in env.items())],
            "resources": {"cpu": self.cfg["cpu"], "memory": self.cfg["memory"]},
        }
        return {
            "location": (self._env or {}).get("location"),
            "identity": self._identity(),
            "properties": {
                "environmentId": self._env_id(),
                "configuration": {
                    "triggerType": "Manual",
                    "replicaTimeout": 1800,
                    "replicaRetryLimit": 0,
                    "manualTriggerConfig": {"parallelism": 1, "replicaCompletionCount": 1},
                    **self._common(values),
                },
                "template": {"containers": [container]},
            },
        }

    async def _exists(self, *kind: str, name: str) -> bool:
        res = await self.run("containerapp", *kind, "show", "--name", name, *self._g(), "-o", "json")
        return bool(res.ok)

    async def _apply(self, kind: tuple[str, ...], name: str, spec: dict[str, Any]) -> Any:
        verb = "update" if await self._exists(*kind, name=name) else "create"
        with self.spec_file(f"{name}.yaml", yaml.safe_dump(spec, sort_keys=False)) as path:
            return await self.run(
                "containerapp",
                *kind,
                verb,
                "--name",
                name,
                *self._g(),
                "--yaml",
                path,
                "-o",
                "json",
                confirmed=True,
                timeout=900,
            )

    async def run_job(self, name: str, spec: dict[str, Any], timeout: float = 1800) -> dict[str, Any]:
        res = await self._apply(("job",), name, spec)
        if not res.ok:
            return {"ok": False, "error": f"creating job {name} failed: {cloud.err(res)}"}
        started = await self.run_json(
            "containerapp",
            "job",
            "start",
            "--name",
            name,
            *self._g(),
            "-o",
            "json",
            what=f"starting job {name}",
            confirmed=True,
        )
        execution = str(started.get("name") or str(started.get("id", "")).rsplit("/", 1)[-1])
        deadline = time.monotonic() + timeout
        status = "Running"
        while time.monotonic() < deadline:
            got = await self.run_json(
                "containerapp",
                "job",
                "execution",
                "show",
                "--name",
                name,
                *self._g(),
                "--job-execution-name",
                execution,
                "-o",
                "json",
                what="checking the job",
            )
            status = str((got.get("properties") or {}).get("status") or "")
            if status in ("Succeeded", "Failed", "Stopped", "Degraded"):
                break
            await asyncio.sleep(5)
        ok = status == "Succeeded"
        return {
            "ok": ok,
            "id": execution,
            "status": status,
            **({} if ok else {"error": f"job {name} {status}"}),
        }

    async def _revision(self, app: str, revision: str) -> dict[str, Any] | None:
        res = await self.run(
            "containerapp",
            "revision",
            "show",
            "--name",
            app,
            "--revision",
            revision,
            *self._g(),
            "-o",
            "json",
        )
        if not res.ok:
            return None
        props: dict[str, Any] = json.loads(res.stdout or "{}").get("properties") or {}
        return props

    async def _wait_revision(self, app: str, revision: str, timeout: float = 600) -> tuple[bool, str]:
        deadline = time.monotonic() + timeout
        props: dict[str, Any] = {}
        while time.monotonic() < deadline:
            props = await self._revision(app, revision) or {}
            prov, health = props.get("provisioningState"), props.get("healthState")
            if prov == "Failed" or health == "Unhealthy" or props.get("runningState") == "Failed":
                return False, f"{revision}: {prov} / {health} / {props.get('runningState')}"
            if prov == "Provisioned" and health in ("Healthy", "None"):
                return True, ""
            await asyncio.sleep(5)
        return False, f"{revision} was not ready after {int(timeout)}s ({props.get('provisioningState')})"

    async def _pin(self, app: str, revision: str) -> Any:
        return await self.run(
            "containerapp",
            "ingress",
            "traffic",
            "set",
            "--name",
            app,
            *self._g(),
            "--revision-weight",
            f"{revision}=100",
            "-o",
            "json",
            confirmed=True,
        )

    async def _public_url(self) -> str | None:
        entry = self.names()["frontend" if "frontend" in cloud.components(self.project) else "backend"]
        res = await self.run("containerapp", "show", "--name", entry, *self._g(), "-o", "json")
        if not res.ok:
            return None
        fqdn = (
            ((json.loads(res.stdout or "{}").get("properties") or {}).get("configuration") or {})
            .get("ingress", {})
            .get("fqdn")
        )
        return f"https://{fqdn}" if fqdn else None

    async def up(self, version: str) -> dict[str, Any]:
        target = await self.check()
        self.registry_host = f"{self.cfg['registry']}.azurecr.io"
        values = self.values(version)
        names = self.names()
        comps = cloud.components(self.project)
        backend_host = names["backend"]
        nginx = (
            cloud.frontend_proxy_conf(self.workspace, self.project, f"http://{backend_host}", backend_host)
            if "frontend" in comps
            else None
        )
        fingerprint = cloud.config_hash(version, values, nginx, self.cfg)
        suffix = cloud.revision_suffix(version, fingerprint)
        revisions = {c: f"{names[c]}--{suffix}" for c in comps}
        found = {c: await self._revision(names[c], r) for c, r in revisions.items()}
        switched = all(p and p.get("provisioningState") == "Provisioned" for p in found.values())
        if switched:
            for comp, rev in revisions.items():
                if not (found[comp] or {}).get("active"):
                    await self.run(
                        "containerapp",
                        "revision",
                        "activate",
                        "--name",
                        names[comp],
                        "--revision",
                        rev,
                        *self._g(),
                        confirmed=True,
                    )
        else:
            migrate = packs.backend_pack(self.project).container_migrate
            job = await self.run_job(
                names["migrate"],
                self.job_spec(self.image("backend", version), values, list(migrate), {}, list(values)),
            )
            if not job["ok"]:
                return {
                    "healthy": False,
                    "reason": f"migration job failed: {job.get('error')}",
                    "job": job.get("id"),
                    "services": await self.status(),
                }
            for comp in comps:  # backend first
                res = await self._apply(
                    (), names[comp], self.app_spec(comp, self.image(comp, version), values, suffix, nginx)
                )
                if not res.ok:
                    return {
                        "healthy": False,
                        "reason": f"deploying {comp} failed: {cloud.err(res)}",
                        "services": await self.status(),
                    }
                ok, why = await self._wait_revision(names[comp], revisions[comp])
                if not ok:
                    return {
                        "healthy": False,
                        "reason": why,
                        "revisions": revisions,
                        "services": await self.status(),
                    }
        for comp, rev in revisions.items():
            pinned = await self._pin(names[comp], rev)
            if not pinned.ok:
                return {
                    "healthy": False,
                    "reason": f"moving traffic to {rev} failed: {cloud.err(pinned)}",
                    "services": await self.status(),
                }
        self.env.url = await self._public_url() or self.env.url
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
        out: list[dict[str, Any]] = []
        for comp in cloud.components(self.project):
            res = await self.run(
                "containerapp", "revision", "list", "--name", self.names()[comp], *self._g(), "-o", "json"
            )
            if not res.ok:
                continue
            for rev in json.loads(res.stdout or "[]"):
                props = rev.get("properties") or {}
                if not props.get("active") and not props.get("trafficWeight"):
                    continue
                running = str(props.get("runningState") or "").lower()
                out.append(
                    {
                        "service": comp,
                        "revision": rev.get("name"),
                        "state": "running"
                        if running in ("running", "runningatmaxscale")
                        else running or "unknown",
                        "health": str(props.get("healthState") or "").lower(),
                        "traffic": props.get("trafficWeight", 0),
                        "replicas": props.get("replicas"),
                        "image": ((props.get("template") or {}).get("containers") or [{}])[0].get("image"),
                    }
                )
        return out

    async def logs(self, service: str | None, lines: int) -> list[str]:
        out: list[str] = []
        for comp in [service] if service else cloud.components(self.project):
            res = await self.run(
                "containerapp",
                "logs",
                "show",
                "--name",
                self.names()[comp],
                *self._g(),
                "--tail",
                str(min(lines, 300)),
                "--type",
                "console",
                "--format",
                "text",
                timeout=120,
            )
            if res.ok:
                out += [f"{comp} | {line}" for line in res.stdout.splitlines()]
        return out[-lines:]

    async def down(self, *, remove_volumes: bool) -> dict[str, Any]:
        problems: list[str] = []
        touched: list[str] = []
        for comp in cloud.components(self.project):
            app = self.names()[comp]
            if not await self._exists(name=app):
                continue
            touched.append(app)
            if remove_volumes:
                res = await self.run(
                    "containerapp", "delete", "--name", app, *self._g(), "--yes", confirmed=True
                )
                if not res.ok:
                    problems.append(f"{app}: {cloud.err(res)}")
                continue
            for rev in await self.status():
                if rev["service"] == comp and rev.get("revision"):
                    res = await self.run(
                        "containerapp",
                        "revision",
                        "deactivate",
                        "--name",
                        app,
                        "--revision",
                        str(rev["revision"]),
                        *self._g(),
                        confirmed=True,
                    )
                    if not res.ok:
                        problems.append(f"{rev['revision']}: {cloud.err(res)}")
        return {
            "ok": not problems,
            "env": self.env.name,
            "apps": touched,
            "volumes_removed": False,
            "note": "the managed database is never deleted by SDLC Forge"
            + ("; container apps deleted" if remove_volumes else "; active revisions deactivated"),
            **({"errors": problems} if problems else {}),
        }

    # -- backup helper ---------------------------------------------------------------------------------------
    def _blob(self) -> tuple[str, str]:
        account, container = str(self.cfg["backup_bucket"]).split("/", 1)
        return account, container

    async def run_dbtool(self, op: str, key: str) -> dict[str, Any]:
        values = self.values(self.project.version)
        account, container = self._blob()
        env = {
            "SDLC_OP": op,
            "SDLC_KEY": key,
            "SDLC_ACCOUNT": account,
            "SDLC_CONTAINER": container,
            "AZURE_CLIENT_ID": self._client_id,
        }
        pg = [k for k in values if k.startswith("PG")]
        spec = self.job_spec(DBTOOL_IMAGE, values, ["sh", "-c", DBTOOL], env, pg)
        # the helper reads the password as PGPASSWORD from the app's own secret
        spec["properties"]["template"]["containers"][0]["env"].append(
            {"name": "PGPASSWORD", "secretRef": secret_name("POSTGRES_PASSWORD")}
        )
        return await self.run_job(self.names()["dbtool"], spec)

    def _blob_args(self, key: str) -> list[str]:
        account, container = self._blob()
        return [
            "--account-name",
            account,
            "--container-name",
            container,
            "--name",
            key,
            "--auth-mode",
            "login",
            *self._sub(),
        ]

    async def download(self, key: str, dest: Path) -> Any:
        rel = dest.relative_to(self.root).as_posix()
        return await self.run(
            "storage", "blob", "download", *self._blob_args(key), "--file", rel, "-o", "none", timeout=1800
        )

    async def upload(self, src: Path, key: str) -> Any:
        rel = src.resolve().relative_to(self.root.resolve()).as_posix()
        return await self.run(
            "storage",
            "blob",
            "upload",
            *self._blob_args(key),
            "--file",
            rel,
            "--overwrite",
            "-o",
            "none",
            timeout=1800,
            confirmed=True,
        )

    async def delete_object(self, key: str) -> Any:
        return await self.run(
            "storage", "blob", "delete", *self._blob_args(key), "-o", "none", confirmed=True
        )
