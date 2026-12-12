"""The ``k8s`` provider: plain Kubernetes manifests applied with kubectl (no Helm needed on this machine).

Per environment: a namespace ``<project>-<env>``, PostgreSQL as a StatefulSet with a volume claim, a migration
Job per version, backend and frontend Deployments (non-root, read-only root filesystem, probes) and a
LoadBalancer service for the public entry point. Secrets are built from the vault and sent to kubectl on
stdin, never written to disk. Every kubectl call names the configured context explicitly, so a deploy can
never land on whatever cluster happens to be current."""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any

import yaml

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.services import containers, packs
from sdlc_forge.services import environments as envs
from sdlc_forge.services.providers import READ_ONLY, Provider, psql_rows

_CONTEXT = re.compile(r"^[A-Za-z0-9._@:/-]{1,200}$")
_NAMESPACE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
POSTGRES_IMAGE = "postgres:16-alpine"
_COMPOSE_ONLY = ("COMPOSE_PROJECT_NAME", "APP_NETWORK", "PUBLIC_BIND", "PUBLIC_PORT", "IMAGE_TAG")


def is_secret(key: str) -> bool:
    """Keys that go into the Secret, never the ConfigMap (DATABASE_URL embeds the password)."""
    return (
        any(w in key for w in ("PASSWORD", "SECRET", "TOKEN", "CREDENTIAL", "PRIVATE", "API_KEY"))
        or key == "DATABASE_URL"
        or key.startswith("ALERT_")
    )


def k8s_config(env: Any) -> dict[str, Any]:
    cfg = dict((env.config or {}).get("k8s") or {})
    if not cfg.get("context"):
        raise SDLCError(f"{env.name} has no Kubernetes context; run env_k8s_configure first")
    return cfg


def validate(
    context: str,
    namespace: str,
    public_port: int,
    replicas: int,
    storage: str,
    expose: str | None = None,
    renderer: str = "kubectl",
) -> dict[str, Any]:
    if not _CONTEXT.match(context) or context.startswith("-"):
        raise SDLCError("context is a kubeconfig context name, e.g. docker-desktop")
    if not _NAMESPACE.match(namespace):
        raise SDLCError("namespace must be a DNS label: lower-case letters, digits and dashes")
    if not 1024 <= public_port <= 65535:
        raise SDLCError("public_port is 1024-65535")
    if not 1 <= replicas <= 10:
        raise SDLCError("replicas is 1-10")
    if not re.match(r"^[1-9][0-9]{0,3}(Mi|Gi)$", storage):
        raise SDLCError("storage looks like 1Gi or 512Mi")
    expose = expose or ("port-forward" if context == "docker-desktop" else "loadbalancer")
    if expose not in ("port-forward", "loadbalancer"):
        raise SDLCError("expose is port-forward (local clusters) or loadbalancer")
    if renderer not in ("kubectl", "helm"):
        raise SDLCError("renderer is kubectl (plain manifests) or helm (the generated chart)")
    return {
        "renderer": renderer,
        "context": context,
        "namespace": namespace,
        "public_port": public_port,
        "replicas": replicas,
        "storage": storage,
        "expose": expose,
    }


def _labels(project: Any, component: str) -> dict[str, str]:
    return {
        "app.kubernetes.io/name": project.slug,
        "app.kubernetes.io/component": component,
        "app.kubernetes.io/managed-by": "sdlc-forge",
    }


def _hardened(uid: int) -> dict[str, Any]:
    return {
        "runAsNonRoot": True,
        "runAsUser": uid,
        "runAsGroup": uid,
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"]},
        "seccompProfile": {"type": "RuntimeDefault"},
    }


def _job_name(version: str) -> str:
    return f"migrate-{re.sub(r'[^a-z0-9]+', '-', version.lower()).strip('-')}-{int(time.time()) % 100000}"


def pull_policy(cfg: dict[str, Any]) -> str:
    """Docker Desktop's cluster pulls locally built images through its mirror of the local engine: Always,
    so a rebuilt tag (the same version built again, or another project's) never runs the node's cached
    copy. Other clusters pull versioned tags from a registry: IfNotPresent."""
    return "Always" if cfg.get("context") == "docker-desktop" else "IfNotPresent"


def local_pulls(docs: list[dict[str, Any]], cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Set the pull policy of every container running a locally built image (``local/...``)."""
    policy = pull_policy(cfg)
    for doc in docs:
        spec = ((doc.get("spec") or {}).get("template") or {}).get("spec") or {}
        if doc.get("kind") == "CronJob":
            spec = doc["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        for c in [*spec.get("containers", []), *spec.get("initContainers", [])]:
            if str(c.get("image", "")).startswith("local/"):
                c["imagePullPolicy"] = policy
    return docs


def manifests(
    project: Any, env: Any, cfg: dict[str, Any], version: str, values: dict[str, str], job: str
) -> list[dict[str, Any]]:
    """Everything except the Secret (which carries the vault values and never touches disk)."""
    ns, slug = cfg["namespace"], project.slug
    image = f"{values.get('REGISTRY') or 'local'}/{slug}-COMPONENT:{version}"
    has_frontend = "frontend" in containers.surfaces(project)
    plain = {k: v for k, v in values.items() if not is_secret(k) and k not in _COMPOSE_ONLY}
    env_from = [{"configMapRef": {"name": "app-config"}}, {"secretRef": {"name": "app-secrets"}}]
    tmp = {"volumes": [{"name": "tmp", "emptyDir": {}}]}
    tmp_mount = [{"name": "tmp", "mountPath": "/tmp"}]  # noqa: S108 - an emptyDir inside the pod
    docs: list[dict[str, Any]] = [
        {
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {"name": ns, "labels": _labels(project, "namespace")},
        },
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "app-config", "namespace": ns},
            "data": plain,
        },
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": "db", "namespace": ns, "labels": _labels(project, "db")},
            "spec": {"selector": _labels(project, "db"), "ports": [{"port": 5432, "targetPort": 5432}]},
        },
        {
            "apiVersion": "apps/v1",
            "kind": "StatefulSet",
            "metadata": {"name": "db", "namespace": ns, "labels": _labels(project, "db")},
            "spec": {
                "serviceName": "db",
                "replicas": 1,
                "selector": {"matchLabels": _labels(project, "db")},
                "template": {
                    "metadata": {"labels": _labels(project, "db")},
                    "spec": {
                        "containers": [
                            {
                                "name": "postgres",
                                "image": POSTGRES_IMAGE,
                                "env": [
                                    {
                                        "name": "POSTGRES_USER",
                                        "valueFrom": {
                                            "configMapKeyRef": {"name": "app-config", "key": "POSTGRES_USER"}
                                        },
                                    },
                                    {
                                        "name": "POSTGRES_DB",
                                        "valueFrom": {
                                            "configMapKeyRef": {"name": "app-config", "key": "POSTGRES_DB"}
                                        },
                                    },
                                    {
                                        "name": "POSTGRES_PASSWORD",
                                        "valueFrom": {
                                            "secretKeyRef": {
                                                "name": "app-secrets",
                                                "key": "POSTGRES_PASSWORD",
                                            }
                                        },
                                    },
                                    {"name": "PGDATA", "value": "/var/lib/postgresql/data/pgdata"},
                                ],
                                "ports": [{"containerPort": 5432}],
                                "readinessProbe": {
                                    "exec": {
                                        "command": ["sh", "-c", 'pg_isready -h 127.0.0.1 -U "$POSTGRES_USER"']
                                    },
                                    "periodSeconds": 5,
                                },
                                "volumeMounts": [{"name": "data", "mountPath": "/var/lib/postgresql/data"}],
                                "resources": {
                                    "requests": {"cpu": "100m", "memory": "128Mi"},
                                    "limits": {"memory": "512Mi"},
                                },
                            }
                        ],
                    },
                },
                "volumeClaimTemplates": [
                    {
                        "metadata": {"name": "data"},
                        "spec": {
                            "accessModes": ["ReadWriteOnce"],
                            "resources": {"requests": {"storage": cfg["storage"]}},
                        },
                    }
                ],
            },
        },
        {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {"name": job, "namespace": ns, "labels": _labels(project, "migrate")},
            "spec": {
                "backoffLimit": 2,
                "ttlSecondsAfterFinished": 3600,
                "template": {
                    "metadata": {"labels": _labels(project, "migrate")},
                    "spec": {
                        "restartPolicy": "Never",
                        # wait for the database instead of failing the first attempts
                        "initContainers": [
                            {
                                "name": "wait-db",
                                "image": POSTGRES_IMAGE,
                                "command": ["sh", "-c", "until pg_isready -h db -p 5432; do sleep 2; done"],
                                "securityContext": _hardened(70),
                            }
                        ],
                        "containers": [
                            {
                                "name": "migrate",
                                "image": image.replace("COMPONENT", "backend"),
                                "imagePullPolicy": "IfNotPresent",
                                "command": packs.backend_pack(project).container_migrate,
                                "envFrom": env_from,
                                "securityContext": _hardened(10001),
                                "volumeMounts": tmp_mount,
                            }
                        ],
                        **tmp,
                    },
                },
            },
        },
        _deployment(
            project,
            ns,
            "backend",
            image.replace("COMPONENT", "backend"),
            cfg["replicas"],
            8000,
            env_from,
            probe_path=("/readyz", "/healthz"),
            uid=10001,
        ),
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": "backend", "namespace": ns, "labels": _labels(project, "backend")},
            "spec": {"selector": _labels(project, "backend"), "ports": [{"port": 8000, "targetPort": 8000}]},
        },
    ]
    fp = packs.frontend_pack(project)
    entry, entry_port = ("frontend", fp.container_port) if has_frontend else ("backend", 8000)
    if has_frontend:
        docs.append(
            _deployment(
                project,
                ns,
                "frontend",
                image.replace("COMPONENT", "frontend"),
                cfg["replicas"],
                fp.container_port,
                None,
                probe_path=fp.probe_paths,
                uid=fp.container_uid,
                env=fp.container_env("http://backend:8000"),
                writable=fp.container_writable,
            )
        )
    docs.append(
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": "public", "namespace": ns, "labels": _labels(project, entry)},
            "spec": {
                # port-forward exposure (local clusters) needs no LoadBalancer, and avoids clashing with
                # whatever the desktop cluster publishes on the same host port
                "type": "ClusterIP" if cfg.get("expose") == "port-forward" else "LoadBalancer",
                "selector": _labels(project, entry),
                "ports": [{"port": cfg["public_port"], "targetPort": entry_port}],
            },
        }
    )
    return local_pulls(docs, cfg)


def _deployment(
    project: Any,
    ns: str,
    component: str,
    image: str,
    replicas: int,
    port: int,
    env_from: Any,
    *,
    probe_path: tuple[str, str],
    uid: int,
    env: dict[str, str] | None = None,
    writable: tuple[str, ...] = ("/tmp",),  # noqa: S108 - paths inside the container
) -> dict[str, Any]:
    volumes = ["tmp" if path == "/tmp" else f"writable-{i}" for i, path in enumerate(writable)]  # noqa: S108
    container: dict[str, Any] = {
        "name": component,
        "image": image,
        "imagePullPolicy": "IfNotPresent",
        "ports": [{"containerPort": port}],
        "readinessProbe": {"httpGet": {"path": probe_path[0], "port": port}, "periodSeconds": 5},
        "livenessProbe": {
            "httpGet": {"path": probe_path[1], "port": port},
            "periodSeconds": 15,
            "initialDelaySeconds": 10,
        },
        "securityContext": _hardened(uid),
        "volumeMounts": [{"name": n, "mountPath": path} for n, path in zip(volumes, writable, strict=True)],
        "resources": {"requests": {"cpu": "50m", "memory": "64Mi"}, "limits": {"memory": "512Mi"}},
    }
    if env_from:
        container["envFrom"] = env_from
    if env:
        container["env"] = [{"name": k, "value": v} for k, v in env.items()]
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": component, "namespace": ns, "labels": _labels(project, component)},
        "spec": {
            "replicas": replicas,
            "selector": {"matchLabels": _labels(project, component)},
            "strategy": {"type": "RollingUpdate", "rollingUpdate": {"maxUnavailable": 0, "maxSurge": 1}},
            "template": {
                "metadata": {"labels": _labels(project, component)},
                "spec": {
                    "containers": [container],
                    "volumes": [{"name": n, "emptyDir": {}} for n in volumes],
                    "automountServiceAccountToken": False,
                },
            },
        },
    }


class K8sProvider(Provider):
    name = "k8s"
    features: frozenset[str] = frozenset()
    strategies: tuple[str, ...] = ("rolling", "blue-green", "canary")

    def effective_strategy(self, requested: str) -> str:
        if self.cfg.get("renderer") == "helm":
            return "rolling"  # Helm upgrades are rolling updates (blue-green/canary use renderer=kubectl)
        return super().effective_strategy(requested)

    @property
    def strategy(self) -> str:
        return self.effective_strategy((self.env.config or {}).get("deploy_strategy", "rolling"))

    #: set by the app at start-up; runs kubectl port-forward when the LoadBalancer is not reachable from here
    procs: Any = None

    @property
    def cfg(self) -> dict[str, Any]:
        return k8s_config(self.env)

    async def kubectl(
        self, *args: str, timeout: float = 300, stdin: bytes | None = None, confirmed: bool = False
    ) -> Any:
        return await self.runner.run(
            ["kubectl", "--context", self.cfg["context"], *args],
            cwd=self.workspace.project_dir(self.project.slug),
            timeout=timeout,
            stdin=stdin,
            confirmed=confirmed,
        )

    def _ns(self) -> list[str]:
        return ["-n", self.cfg["namespace"]]

    async def check(self) -> dict[str, Any]:
        cfg = self.cfg
        res = await self.kubectl("version", "-o", "json", timeout=60)
        if not res.ok:
            raise SDLCError(
                f"Kubernetes context {cfg['context']!r} is not reachable: {(res.stderr or res.stdout).strip()[-300:]}"
            )
        server = json.loads(res.stdout or "{}").get("serverVersion", {}).get("gitVersion")
        if not self.env.url:
            self.env.url = f"http://127.0.0.1:{cfg['public_port']}"
        return {"target": f"kubernetes {cfg['context']}/{cfg['namespace']}", "server": server}

    async def ship(self, images: dict[str, Any]) -> dict[str, Any]:
        # Docker Desktop's Kubernetes runs on the same engine: locally built images are already there. Other
        # clusters need a registry (image_push, then set REGISTRY for the environment).
        if self.cfg["context"] == "docker-desktop":
            return {c: "shared with the local Docker engine" for c in images}
        registry = ((self.env.config or {}).get("values") or {}).get("REGISTRY")
        if not registry or registry == "local":
            raise SDLCError(
                f"context {self.cfg['context']!r} cannot see local images; push them (image_push) and set "
                "REGISTRY for the environment with config_set"
            )
        return {c: f"pulled from {registry}" for c in images}

    def _values(self, version: str) -> dict[str, str]:
        rendered = envs.render(
            self.s, self.vault, self.workspace, self.project, self.env.name, image_tag=version
        )
        path = self.workspace.project_dir(self.project.slug) / rendered["file"].split("/", 1)[1]
        values: dict[str, str] = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                values[k] = v
        path.unlink(missing_ok=True)  # the cluster gets its own copy as a Secret
        for key in [k for k in values if k.startswith("OFFSITE_") or k == "GRAFANA_ADMIN_PASSWORD"]:
            del values[key]  # tooling credentials, not application configuration
        name = values["POSTGRES_USER"]
        values["DATABASE_URL"] = (
            f"postgresql+psycopg://{name}:{values['POSTGRES_PASSWORD']}@db:5432/{values['POSTGRES_DB']}"
        )
        values["CORS_ORIGINS"] = json.dumps([self.env.url.rstrip("/")] if self.env.url else [])
        return values

    def _secret(self, values: dict[str, str]) -> bytes:
        secret_keys = [k for k in values if is_secret(k)]
        doc = {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "Opaque",
            "metadata": {"name": "app-secrets", "namespace": self.cfg["namespace"]},
            "stringData": {k: values[k] for k in secret_keys},
        }
        text: str = yaml.safe_dump(doc)
        return text.encode()

    async def up(self, version: str) -> dict[str, Any]:
        from sdlc_forge.services import k8s_rollouts as ro

        if self.cfg.get("renderer") == "helm":
            return await ro.helm_up(self, version)
        if self.strategy == "blue-green":
            return await ro.bluegreen_up(self, version)
        if self.strategy == "canary":
            return await ro.canary_up(self, version)
        return await self.rolling_up(version)

    async def finalize(self, version: str) -> dict[str, Any]:
        from sdlc_forge.services import k8s_rollouts as ro

        if self.cfg.get("renderer") != "helm" and self.strategy == "canary":
            return await ro.canary_finalize(self, version)
        return await super().finalize(version)

    async def revert(self, version: str) -> dict[str, Any]:
        from sdlc_forge.services import k8s_rollouts as ro

        if self.cfg.get("renderer") == "helm":
            return await ro.helm_revert(self, version)
        if self.strategy == "canary":
            return await ro.canary_abort(self, version)
        return await self.up(version)  # blue-green: switches back to the color that still runs it

    async def rolling_up(self, version: str) -> dict[str, Any]:
        await self.check()
        values = self._values(version)
        job = _job_name(version)
        docs = manifests(self.project, self.env, self.cfg, version, values, job)
        out_dir = self.workspace.project_path(self.project.slug, f"deploy/k8s/{self.env.name}")
        out_dir.mkdir(parents=True, exist_ok=True)
        manifest = out_dir / "manifests.yaml"
        self.workspace.write_text(
            manifest,
            f"# Generated by SDLC Forge for {self.env.name} {version} (secrets are applied separately).\n"
            + yaml.safe_dump_all(docs, sort_keys=False, width=1000),
        )
        ns = await self.kubectl("apply", "-f", "-", stdin=yaml.safe_dump(docs[0]).encode(), confirmed=True)
        if not ns.ok:
            return {"healthy": False, "reason": "creating the namespace failed", "output_tail": _tail(ns)}
        sec = await self.kubectl("apply", "-f", "-", stdin=self._secret(values), confirmed=True)
        if not sec.ok:
            return {"healthy": False, "reason": "applying the secret failed", "output_tail": _tail(sec)}
        res = await self.kubectl("apply", "-f", str(manifest), timeout=300, confirmed=True)
        if not res.ok:
            return {"healthy": False, "reason": "kubectl apply failed", "output_tail": _tail(res)}
        mig = await self.kubectl(
            "wait", *self._ns(), "--for=condition=complete", f"job/{job}", "--timeout=300s", timeout=330
        )
        if not mig.ok:
            logs = await self.kubectl("logs", *self._ns(), f"job/{job}", "--tail=30", timeout=60)
            return {
                "healthy": False,
                "reason": "migration job failed",
                "output_tail": _tail(logs) or _tail(mig),
                "services": await self.status(),
            }
        for comp in (
            ("backend", "frontend") if "frontend" in containers.surfaces(self.project) else ("backend",)
        ):
            ro = await self.kubectl(
                "rollout", "status", *self._ns(), f"deployment/{comp}", "--timeout=240s", timeout=270
            )
            if not ro.ok:
                return {
                    "healthy": False,
                    "reason": f"{comp} rollout did not finish",
                    "output_tail": _tail(ro),
                    "services": await self.status(),
                }
        # Deployments of the blue-green and canary layouts are replaced by the plain ones now
        await self.kubectl(
            "delete",
            "deployment",
            *self._ns(),
            "-l",
            "sdlc-forge/track",
            "--ignore-not-found",
            confirmed=True,
        )
        public = await self._expose()
        healthy = await self._wait_public(90)
        return {
            "healthy": healthy,
            "services": await self.status(),
            "public": public,
            "manifest": self.workspace.relative(manifest),
            **({} if healthy else {"reason": f"{self.env.url} did not answer /healthz"}),
        }

    def _forward_name(self) -> str:
        return f"port-forward-{self.project.slug}-{self.env.name}"

    def _stop_forward(self) -> None:
        if self.procs is None:
            return
        for proc in list(self.procs.procs.values()):
            if proc.name == self._forward_name() and proc.popen.poll() is None:
                self.procs.stop(proc.id)

    async def _expose(self) -> str:
        """Make env.url reach the public Service. ``loadbalancer``: the cluster's load balancer does it.
        ``port-forward`` (local clusters such as Docker Desktop): keep a kubectl port-forward on 127.0.0.1;
        it is restarted after every rollout because a forward stays bound to the pod it picked, and stopped by
        env_down. It lives as long as this server process."""
        self._stop_forward()
        port = str(self.cfg["public_port"])
        if self.cfg.get("expose", "loadbalancer") != "port-forward":
            res = await self.kubectl(
                "get",
                "svc",
                "public",
                *self._ns(),
                "-o",
                "jsonpath={.status.loadBalancer.ingress[0].ip}{.status.loadBalancer.ingress[0].hostname}",
                timeout=60,
            )
            return f"LoadBalancer {(res.stdout.strip() if res.ok else '') or '(pending)'}:{port}"
        if self.procs is None:
            raise SDLCError("port-forward exposure needs the server's process manager")
        self.procs.start(
            self._forward_name(),
            [
                "kubectl",
                "--context",
                self.cfg["context"],
                "-n",
                self.cfg["namespace"],
                "port-forward",
                "--address",
                "127.0.0.1",
                "svc/public",
                f"{port}:{port}",
            ],
            cwd=self.workspace.project_dir(self.project.slug),
            url=self.env.url,
        )
        return f"port-forward 127.0.0.1:{port} -> svc/public"

    async def _wait_public(self, timeout: float) -> bool:
        from sdlc_forge.services import testing as tst

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if tst._get(f"{(self.env.url or '').rstrip('/')}/healthz", timeout=3)[0] == 200:
                    return True
            except OSError:
                pass
            await asyncio.sleep(3)
        return False

    # Only the fields we need, one pod per line: full pod JSON is large and contains token-like keys that the
    # runner's redactor masks, which would corrupt it.
    _PODS = (
        r"{range .items[*]}{.metadata.name}|{.metadata.labels.app\.kubernetes\.io/component}|{.status.phase}|"
        r"{.status.containerStatuses[*].ready}|{.status.containerStatuses[*].restartCount}|"
        r"{.status.containerStatuses[*].state.waiting.reason}|{.status.containerStatuses[0].image}|"
        r"{.metadata.deletionTimestamp}|{.metadata.labels.serving\.knative\.dev/revision}{'\n'}{end}"
    )

    async def status(self) -> list[dict[str, Any]]:
        res = await self.kubectl("get", "pods", *self._ns(), "-o", f"jsonpath={self._PODS}", timeout=60)
        return parse_pods(res.stdout) if res.ok else []

    async def logs(self, service: str | None, lines: int) -> list[str]:
        comps = [service] if service else ["backend", "frontend", "db"]
        out: list[str] = []
        for comp in comps:
            # by label: the Deployments are named differently per layout (backend, backend-blue, app-backend)
            res = await self.kubectl(
                "logs",
                *self._ns(),
                "-l",
                f"app.kubernetes.io/component={comp}",
                f"--tail={lines}",
                "--all-containers=true",
                "--max-log-requests=10",
                timeout=60,
            )
            if res.ok:
                out += [f"{comp} | {line}" for line in res.stdout.splitlines()]
        return out[-lines:]

    async def down(self, *, remove_volumes: bool) -> dict[str, Any]:
        self._stop_forward()
        if remove_volumes:
            res = await self.kubectl(
                "delete", "namespace", self.cfg["namespace"], "--wait=true", timeout=300, confirmed=True
            )
        else:  # keep the namespace, config and the database volume; just stop the pods
            res = await self.kubectl(
                "scale", *self._ns(), "deployment,statefulset", "--all", "--replicas=0", confirmed=True
            )
        return {
            "ok": res.ok,
            "env": self.env.name,
            "volumes_removed": remove_volumes,
            "output_tail": _tail(res),
        }

    async def _db_pod(self, start_db: bool) -> str:
        pods = [p for p in await self.status() if p["service"] == "db" and p["state"] == "running"]
        if not pods:
            if not start_db:
                raise SDLCError(
                    f"the {self.env.name} database is not running; start the environment first (env_up)"
                )
            await self.kubectl("scale", *self._ns(), "statefulset/db", "--replicas=1", confirmed=True)
            await self.kubectl(
                "wait", *self._ns(), "--for=condition=ready", "pod/db-0", "--timeout=180s", timeout=200
            )
        return "db-0"

    async def _exec_db(self, pod: str, *cmd: str, timeout: float = 900) -> Any:
        return await self.kubectl("exec", *self._ns(), pod, "-c", "postgres", "--", *cmd, timeout=timeout)

    async def sql(self, query: str) -> list[list[str]]:
        pod = await self._db_pod(False)
        user = containers.db_name(self.project)
        res = await self._exec_db(
            pod,
            "env",
            READ_ONLY,
            "psql",
            "-U",
            user,
            "-d",
            user,
            "-XqtA",
            "-F",
            "\t",
            "-c",
            query,
            timeout=120,
        )
        if not res.ok:
            raise SDLCError(
                f"reading the {self.env.name} database failed: {(res.stderr or res.stdout).strip()[-300:]}"
            )
        return psql_rows(res.stdout)

    async def backup(self, *, start_db: bool = False) -> dict[str, Any]:
        try:
            pod = await self._db_pod(start_db)
        except SDLCError:
            raise
        user = containers.db_name(self.project)
        stamp, dest = self._backup_path()
        inside = f"/tmp/sdlc-backup-{stamp}.dump"  # noqa: S108 - path inside the database pod
        res = await self._exec_db(pod, "pg_dump", "-U", user, "-d", user, "-Fc", "-f", inside)
        if not res.ok:
            raise SDLCError(f"pg_dump failed: {(res.stderr or res.stdout).strip()[-300:]}")
        rel = dest.relative_to(self.workspace.project_dir(self.project.slug)).as_posix()
        cp = await self.kubectl(
            "cp", "-c", "postgres", f"{self.cfg['namespace']}/{pod}:{inside}", rel, timeout=300
        )
        await self._exec_db(pod, "rm", "-f", inside, timeout=60)
        if not cp.ok or not dest.is_file():
            raise SDLCError(f"copying the backup out failed: {(cp.stderr or cp.stdout).strip()[-300:]}")
        return {"env": self.env.name, "file": self.workspace.relative(dest), "bytes": dest.stat().st_size}

    async def restore(self, src: Path) -> dict[str, Any]:
        pod = await self._db_pod(False)
        user = containers.db_name(self.project)
        inside = "/tmp/sdlc-restore.dump"  # noqa: S108 - path inside the database pod
        rel = src.relative_to(self.workspace.project_dir(self.project.slug)).as_posix()
        cp = await self.kubectl(
            "cp", "-c", "postgres", rel, f"{self.cfg['namespace']}/{pod}:{inside}", timeout=300
        )
        if not cp.ok:
            raise SDLCError(f"copying the backup in failed: {(cp.stderr or cp.stdout).strip()[-300:]}")
        res = await self._exec_db(
            pod,
            "pg_restore",
            "-U",
            user,
            "-d",
            user,
            "--clean",
            "--if-exists",
            "--no-owner",
            inside,
            timeout=1800,
        )
        await self._exec_db(pod, "rm", "-f", inside, timeout=60)
        return {"ok": res.ok, **({} if res.ok else {"error": res.stderr.strip()[-400:]})}


def _tail(res: Any) -> list[str]:
    text: str = res.stdout + res.stderr
    return text.strip().splitlines()[-15:]


def parse_pods(text: str) -> list[dict[str, Any]]:
    out = []
    for line in text.splitlines():
        parts = line.split("|")
        if len(parts) not in (7, 9) or not parts[0]:
            continue
        deleting, revision = parts[7:9] if len(parts) == 9 else ("", "")
        if deleting:
            continue  # shutting down (a finished rollout, a scale-down): not part of the running set
        name, component, phase, ready, restarts, waiting, image = parts[:7]
        phase = phase.lower()
        readies = ready.split()
        is_ready = bool(readies) and all(r == "true" for r in readies)
        done = phase in ("succeeded", "failed")
        out.append(
            {
                "service": component or name,
                "pod": name,
                "state": "exited" if done else ("running" if phase == "running" else phase),
                "health": "healthy"
                if is_ready
                else ((waiting.split() or [""])[0] or ("" if done else "starting")),
                "exit_code": 0 if phase == "succeeded" else (1 if phase == "failed" else None),
                "image": image or None,
                "restarts": sum(int(x) for x in restarts.split() if x.isdigit()),
                **({"revision": revision} if revision else {}),
            }
        )
    return out
