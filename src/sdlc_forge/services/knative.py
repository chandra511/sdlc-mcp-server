"""The ``knative`` provider: Knative Serving (the open-source engine behind Google Cloud Run) with Kourier.

Per environment, in namespace ``<project>-<env>``: the same ConfigMap, Secret (from the vault, sent on stdin)
and PostgreSQL StatefulSet as the ``k8s`` provider, a migration Job that must finish before anything rolls
out, then Knative Services ``backend`` and ``frontend``. Each deploy creates named revisions
(``backend-v1-2-0-<fingerprint>``) and pins 100% of the traffic to them, so a rollback to a version whose
revisions still exist is only a traffic switch: no new pods, no migration.

The frontend's nginx proxies the API to ``http://backend:8000`` in Compose and Kubernetes. Here the backend is
reached through Knative's internal route (``backend.<ns>.svc.cluster.local``, port 80, via Kourier), so the
provider mounts a copy of the project's nginx.conf with that upstream; calls from the frontend follow the
backend's traffic split and wake a backend that scaled to zero.

Public entry: ``http://<frontend|backend>.<ns>.<domain>``. On Docker Desktop the domain is
``127.0.0.1.sslip.io`` (public wildcard DNS that answers 127.0.0.1, Knative's own quick-start choice) and a
managed ``kubectl port-forward`` of the Kourier gateway serves ``public_port`` on 127.0.0.1.

``install`` applies the official release manifests of Knative Serving and net-kourier (pinned versions below)
and sets the ingress class, the domain, tag resolution (locally built images are not in a registry) and
emptyDir support."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

import yaml

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.services import cloud, containers, k8s

# Pinned releases, newest first, with the oldest Kubernetes each supports (Knative's webhook and controllers
# refuse to start on an older cluster). install() picks the newest one the cluster can run.
RELEASES: tuple[tuple[tuple[int, int], str, str], ...] = (
    ((1, 35), "1.24.1", "1.24.2"),
    ((1, 34), "1.23.1", "1.23.2"),
)
KNATIVE_SERVING_VERSION, KOURIER_VERSION = RELEASES[0][1], RELEASES[0][2]


def manifests(serving: str, kourier: str) -> tuple[str, ...]:
    base = f"https://github.com/knative/serving/releases/download/knative-v{serving}"
    return (
        f"{base}/serving-crds.yaml",
        f"{base}/serving-core.yaml",
        f"https://github.com/knative-extensions/net-kourier/releases/download/knative-v{kourier}/kourier.yaml",
    )


MANIFESTS = manifests(KNATIVE_SERVING_VERSION, KOURIER_VERSION)


def release_for(server: tuple[int, int]) -> tuple[str, str]:
    """(Knative Serving, Kourier) versions for a cluster at Kubernetes ``server`` (major, minor)."""
    for minimum, serving, kourier in RELEASES:
        if server >= minimum:
            return serving, kourier
    oldest = RELEASES[-1][0]
    raise SDLCError(
        f"the cluster runs Kubernetes {server[0]}.{server[1]}; the pinned Knative releases need "
        f"{oldest[0]}.{oldest[1]} or newer: upgrade the cluster (Docker Desktop: update Docker Desktop)"
    )


def server_version(version_json: str) -> tuple[int, int]:
    """(major, minor) from ``kubectl version -o json``; minors such as "34+" are allowed."""
    info = json.loads(version_json or "{}").get("serverVersion") or {}
    try:
        return int(re.sub(r"\D", "", str(info["major"]))), int(re.sub(r"\D", "", str(info["minor"])))
    except (KeyError, ValueError) as exc:
        raise SDLCError("could not read the cluster's Kubernetes version") from exc


LOCAL_DOMAIN = "127.0.0.1.sslip.io"
_DOMAIN = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,200}[a-z0-9])?$")
_BASE_KINDS = ("Namespace", "ConfigMap", "StatefulSet", "Job")


def validate(
    context: str,
    namespace: str,
    public_port: int,
    storage: str,
    expose: str | None,
    domain: str | None,
    min_scale: int,
    max_scale: int,
) -> dict[str, Any]:
    base = k8s.validate(context, namespace, public_port, 1, storage, expose)
    if not 0 <= min_scale <= 10 or not 1 <= max_scale <= 50 or min_scale > max_scale:
        raise SDLCError("min_scale is 0-10 (0 = scale to zero when idle), max_scale 1-50 and >= min_scale")
    if domain is not None and not _DOMAIN.match(domain):
        raise SDLCError("domain is a DNS name such as apps.example.com")
    return {**base, "domain": domain, "min_scale": min_scale, "max_scale": max_scale}


def knative_config(env: Any) -> dict[str, Any]:
    cfg = dict((env.config or {}).get("knative") or {})
    if not cfg.get("context"):
        raise SDLCError(f"{env.name} has no Knative settings; run env_knative_configure first")
    return cfg


def revision_names(project: Any, suffix: str) -> dict[str, str]:
    return {comp: f"{comp}-{suffix}" for comp in cloud.components(project)}


def base_manifests(
    project: Any,
    env: Any,
    cfg: dict[str, Any],
    version: str,
    values: dict[str, str],
    job: str,
    nginx_conf: str | None,
) -> list[dict[str, Any]]:
    """Namespace, ConfigMap, PostgreSQL and the migration Job: the k8s provider's documents without its
    Deployments and Services (the database Service stays)."""
    docs = [
        d
        for d in k8s.manifests(project, env, cfg, version, values, job)
        if d["kind"] in _BASE_KINDS or (d["kind"] == "Service" and d["metadata"]["name"] == "db")
    ]
    if nginx_conf is not None:
        docs.append(
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": "frontend-nginx", "namespace": cfg["namespace"]},
                "data": {"default.conf": nginx_conf},
            }
        )
    return docs


def service_manifest(
    project: Any,
    cfg: dict[str, Any],
    component: str,
    revision: str,
    image: str,
    fingerprint: str,
    version: str,
    *,
    nginx_conf: bool,
) -> dict[str, Any]:
    backend = component == "backend"
    port, uid = (8000, 10001) if backend else (8080, 101)
    labels = {**k8s._labels(project, component), "sdlc-forge/version": cloud.slugify(version, 60)}
    mounts: list[dict[str, Any]] = [{"name": "tmp", "mountPath": "/tmp"}]  # noqa: S108 - an emptyDir inside the pod
    volumes: list[dict[str, Any]] = [{"name": "tmp", "emptyDir": {}}]
    if not backend and nginx_conf:
        mounts.append({"name": "nginx", "mountPath": "/etc/nginx/conf.d", "readOnly": True})
        volumes.append({"name": "nginx", "configMap": {"name": "frontend-nginx"}})
    container: dict[str, Any] = {
        "name": component,
        "image": image,
        "imagePullPolicy": "IfNotPresent",
        "ports": [{"containerPort": port}],
        "readinessProbe": {"httpGet": {"path": "/readyz" if backend else "/"}, "periodSeconds": 5},
        "livenessProbe": {
            "httpGet": {"path": "/healthz" if backend else "/"},
            "periodSeconds": 15,
            "initialDelaySeconds": 10,
        },
        "securityContext": k8s._hardened(uid),
        "volumeMounts": mounts,
        "resources": {"requests": {"cpu": "50m", "memory": "64Mi"}, "limits": {"memory": "512Mi"}},
    }
    if backend:
        container["envFrom"] = [
            {"configMapRef": {"name": "app-config"}},
            {"secretRef": {"name": "app-secrets"}},
        ]
    return {
        "apiVersion": "serving.knative.dev/v1",
        "kind": "Service",
        "metadata": {
            "name": component,
            "namespace": cfg["namespace"],
            "labels": k8s._labels(project, component),
        },
        "spec": {
            "template": {
                "metadata": {
                    "name": revision,
                    "labels": labels,
                    "annotations": {
                        "autoscaling.knative.dev/min-scale": str(cfg.get("min_scale", 0)),
                        "autoscaling.knative.dev/max-scale": str(cfg.get("max_scale", 3)),
                        "sdlc-forge/fingerprint": fingerprint,
                    },
                },
                "spec": {"containers": [container], "volumes": volumes},
            },
            "traffic": [{"revisionName": revision, "percent": 100}],
        },
    }


class KnativeProvider(k8s.K8sProvider):
    """Knative Serving on a Kubernetes context. Reuses the k8s provider's kubectl plumbing, pod status,
    database pod, backup and restore."""

    name = "knative"
    features: frozenset[str] = frozenset()
    # Every deploy starts a new named revision beside the old one and moves 100% of the traffic once it is
    # ready; rollback moves the traffic back. That is blue-green, whatever was requested: the k8s
    # provider's rolling/canary Deployments do not apply to Knative Services.
    strategies = ("blue-green",)

    @property
    def cfg(self) -> dict[str, Any]:
        return knative_config(self.env)

    async def status(self) -> list[dict[str, Any]]:
        """The pods, without those of revisions that take no traffic: a failed revision that was rolled
        back keeps a crash-looping pod until Knative's progress deadline retires it, and it serves nothing."""
        pods = await super().status()
        res = await self.kubectl(
            "get",
            "ksvc",
            *self._ns(),
            "-o",
            r"jsonpath={range .items[*]}{range .status.traffic[*]}{.revisionName}={.percent}{'\n'}{end}{end}",
            timeout=60,
        )
        serving = {
            name
            for name, _, pct in (line.partition("=") for line in res.stdout.splitlines() if res.ok)
            if name and pct.strip() not in ("", "0")
        }
        if not serving:
            return pods
        pods = [x for x in pods if not x.get("revision") or x["revision"] in serving]
        # Pods of a serving revision come and go (scale from and to zero): one still starting while
        # Knative reports its revision Ready is normal, so the revision's readiness counts for it
        rev = await self.kubectl(
            "get",
            "revisions",
            *self._ns(),
            "-o",
            r"jsonpath={range .items[*]}{.metadata.name}="
            r"{.status.conditions[?(@.type=='Ready')].status}{'\n'}{end}",
            timeout=60,
        )
        ready = {
            n for n, _, st in (ln.partition("=") for ln in rev.stdout.splitlines() if rev.ok) if st == "True"
        }
        for x in pods:
            if x.get("revision") in ready and x["health"] == "starting":
                x["health"] = "healthy"
                x["note"] = "pod starting; its revision is Ready"
        return pods

    async def installed(self) -> bool:
        res = await self.kubectl("get", "crd", "services.serving.knative.dev", "-o", "name", timeout=60)
        return res.ok and "services.serving.knative.dev" in res.stdout

    async def cluster_domain(self) -> str:
        res = await self.kubectl(
            "get", "configmap", "config-domain", "-n", "knative-serving", "-o", "jsonpath={.data}", timeout=60
        )
        data = json.loads(res.stdout or "{}") if res.ok and res.stdout.strip() else {}
        # a key with an empty value is the default domain; "_example" is the documentation block
        found = [k for k, v in data.items() if not k.startswith("_") and not str(v).strip()]
        return found[0] if found else "svc.cluster.local"

    async def install(self, *, domain: str | None = None) -> dict[str, Any]:
        """Apply the pinned Knative Serving + Kourier release manifests (the newest release the cluster's
        Kubernetes version supports) and configure them. Idempotent."""
        steps: list[dict[str, Any]] = []
        res = await self.kubectl("version", "-o", "json", timeout=60)
        if not res.ok:
            return {"ok": False, "steps": steps, "output_tail": cloud.tail(res)}
        serving, kourier = release_for(server_version(res.stdout))
        for url in manifests(serving, kourier):
            res = await self.kubectl("apply", "-f", url, timeout=600, confirmed=True)
            steps.append({"apply": url.rsplit("/", 1)[1], "ok": res.ok})
            if not res.ok:
                return {"ok": False, "steps": steps, "output_tail": cloud.tail(res)}
            if url.endswith("serving-crds.yaml"):
                await self.kubectl(
                    "wait",
                    "--for=condition=Established",
                    "crd/services.serving.knative.dev",
                    "--timeout=120s",
                    timeout=150,
                )
        # the config maps are validated by Knative's webhook: it must be running first
        for ns in ("knative-serving", "kourier-system"):
            res = await self.kubectl(
                "wait",
                "-n",
                ns,
                "--for=condition=Available",
                "deployment",
                "--all",
                "--timeout=300s",
                timeout=330,
            )
            steps.append({"ready": ns, "ok": res.ok})
            if not res.ok:
                return {"ok": False, "steps": steps, "output_tail": cloud.tail(res)}
        local = self.cfg.get("expose") == "port-forward"
        patches = {
            "config-network": {"ingress-class": "kourier.ingress.networking.knative.dev"},
            "config-domain": {(domain or (LOCAL_DOMAIN if local else "example.com")): ""},
            # Images built on this machine are not in a registry, and ``local/<name>`` parses as a Docker Hub
            # name, so on a local cluster Knative must not resolve Docker Hub tags to digests (the node still
            # pulls through Docker Desktop's mirror of the local engine). Real clusters keep digest pinning.
            "config-deployment": {
                "registries-skipping-tag-resolving": "kind.local,ko.local,dev.local"
                + (",index.docker.io,docker.io" if local else "")
            },
            "config-features": {"kubernetes.podspec-emptydir": "enabled"},
        }
        for name, data in patches.items():
            res = await self.kubectl(
                "patch",
                "configmap",
                name,
                "-n",
                "knative-serving",
                "--type",
                "merge",
                "-p",
                json.dumps({"data": data}),
                confirmed=True,
                timeout=60,
            )
            steps.append({"configure": name, "ok": res.ok})
            if not res.ok:
                return {"ok": False, "steps": steps, "output_tail": cloud.tail(res)}
        return {
            "ok": True,
            "knative_serving": serving,
            "kourier": kourier,
            "domain": await self.cluster_domain(),
            "steps": steps,
        }

    async def check(self) -> dict[str, Any]:
        cfg = self.cfg
        res = await self.kubectl("version", "-o", "json", timeout=60)
        if not res.ok:
            raise SDLCError(f"Kubernetes context {cfg['context']!r} is not reachable: {cloud.err(res)}")
        if not await self.installed():
            raise SDLCError(
                f"Knative Serving is not installed on {cfg['context']!r}; "
                "run env_knative_configure install=true"
            )
        domain = cfg.get("domain") or await self.cluster_domain()
        entry = "frontend" if "frontend" in containers.surfaces(self.project) else "backend"
        port = f":{cfg['public_port']}" if cfg.get("expose") == "port-forward" else ""
        self.env.url = f"http://{entry}.{cfg['namespace']}.{domain}{port}"
        server = json.loads(res.stdout or "{}").get("serverVersion", {}).get("gitVersion")
        return {
            "target": f"knative {cfg['context']}/{cfg['namespace']}",
            "server": server,
            "url": self.env.url,
        }

    def _nginx_conf(self) -> str | None:
        if "frontend" not in containers.surfaces(self.project):
            return None
        host = f"backend.{self.cfg['namespace']}.svc.cluster.local"
        return cloud.frontend_proxy_conf(self.workspace, self.project, f"http://{host}", host)

    async def revision_ready(self, name: str) -> tuple[str, str]:
        """(status, message) of a revision's Ready condition; ("", "") when it does not exist."""
        res = await self.kubectl(
            "get",
            "revision",
            name,
            *self._ns(),
            "-o",
            'jsonpath={.status.conditions[?(@.type=="Ready")].status}|'
            '{.status.conditions[?(@.type=="Ready")].message}',
            timeout=60,
        )
        if not res.ok:
            return "", ""
        status, _, message = res.stdout.strip().partition("|")
        return status, message

    async def _wait_revision(self, name: str, timeout: float = 300) -> tuple[bool, str]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        status, message = "", ""
        while loop.time() < deadline:
            status, message = await self.revision_ready(name)
            if status == "True":
                return True, ""
            if status == "False" and message:
                return False, message
            await asyncio.sleep(3)
        return False, message or f"revision {name} was not ready after {int(timeout)}s"

    async def set_traffic(self, revisions: dict[str, str]) -> list[str]:
        failed = []
        for comp, rev in revisions.items():
            patch = {"spec": {"traffic": [{"revisionName": rev, "percent": 100}]}}
            res = await self.kubectl(
                "patch", "ksvc", comp, *self._ns(), "--type", "merge", "-p", json.dumps(patch), confirmed=True
            )
            if not res.ok:
                failed.append(f"{comp}: {cloud.err(res)}")
        return failed

    async def traffic(self) -> dict[str, Any]:
        res = await self.kubectl(
            "get",
            "ksvc",
            *self._ns(),
            "-o",
            r"jsonpath={range .items[*]}{.metadata.name}|"
            r"{range .status.traffic[*]}{.revisionName}={.percent} {end}"
            r"|{.status.latestCreatedRevisionName}{'\n'}{end}",
            timeout=60,
        )
        out: dict[str, Any] = {}
        for line in (res.stdout if res.ok else "").splitlines():
            parts = line.split("|")
            if len(parts) == 3 and parts[0]:
                split = dict(x.split("=", 1) for x in parts[1].split() if "=" in x)
                out[parts[0]] = {"traffic": {k: int(v or 0) for k, v in split.items()}, "latest": parts[2]}
        return out

    async def up(self, version: str) -> dict[str, Any]:
        target = await self.check()
        values = self._values(version)
        nginx = self._nginx_conf()
        image = f"{values.get('REGISTRY') or 'local'}/{self.project.slug}-COMPONENT:{version}"
        fingerprint = cloud.config_hash(
            version, values, nginx, self.cfg.get("min_scale"), self.cfg.get("max_scale")
        )
        revisions = revision_names(self.project, cloud.revision_suffix(version, fingerprint))
        # Rollback (or a repeat deploy of an unchanged version): the revisions are still there and ready, so
        # only the traffic moves. No pods are replaced and the migration does not run again.
        ready = [await self.revision_ready(r) for r in revisions.values()]
        if all(st == "True" for st, _ in ready):
            failed = await self.set_traffic(revisions)
            public = await self._expose()
            healthy = not failed and await cloud.wait_http(self.env.url, 120)
            return {
                "healthy": healthy,
                "switched_traffic": True,
                "revisions": revisions,
                "traffic": await self.traffic(),
                "services": await self.status(),
                "public": public,
                **(
                    {}
                    if healthy
                    else {"reason": "; ".join(failed) or f"{self.env.url} did not answer /healthz"}
                ),
            }
        job = k8s._job_name(version)
        docs = base_manifests(self.project, self.env, self.cfg, version, values, job, nginx)
        services = [
            service_manifest(
                self.project,
                self.cfg,
                comp,
                rev,
                image.replace("COMPONENT", comp),
                fingerprint,
                version,
                nginx_conf=nginx is not None,
            )
            for comp, rev in revisions.items()
        ]
        k8s.local_pulls(services, self.cfg)
        out_dir = self.workspace.project_path(self.project.slug, f"deploy/knative/{self.env.name}")
        out_dir.mkdir(parents=True, exist_ok=True)
        manifest = out_dir / "manifests.yaml"
        self.workspace.write_text(
            manifest,
            f"# Generated by SDLC Forge for {self.env.name} {version} (secrets are applied separately).\n"
            + yaml.safe_dump_all([*docs, *services], sort_keys=False, width=1000),
        )
        ns = await self.kubectl("apply", "-f", "-", stdin=yaml.safe_dump(docs[0]).encode(), confirmed=True)
        if not ns.ok:
            return {
                "healthy": False,
                "reason": "creating the namespace failed",
                "output_tail": cloud.tail(ns),
            }
        sec = await self.kubectl("apply", "-f", "-", stdin=self._secret(values), confirmed=True)
        if not sec.ok:
            return {"healthy": False, "reason": "applying the secret failed", "output_tail": cloud.tail(sec)}
        base = await self.kubectl(
            "apply", "-f", "-", stdin=yaml.safe_dump_all(docs[1:]).encode(), timeout=300, confirmed=True
        )
        if not base.ok:
            return {"healthy": False, "reason": "kubectl apply failed", "output_tail": cloud.tail(base)}
        mig = await self.kubectl(
            "wait", *self._ns(), "--for=condition=complete", f"job/{job}", "--timeout=300s", timeout=330
        )
        if not mig.ok:
            logs = await self.kubectl("logs", *self._ns(), f"job/{job}", "--tail=30", timeout=60)
            return {
                "healthy": False,
                "reason": "migration job failed",
                "output_tail": cloud.tail(logs) or cloud.tail(mig),
                "services": await self.status(),
            }
        for doc in services:  # backend first: the frontend's nginx resolves the backend's route at start
            comp, rev = doc["metadata"]["name"], doc["spec"]["template"]["metadata"]["name"]
            res = await self.kubectl(
                "apply", "-f", "-", stdin=yaml.safe_dump(doc).encode(), timeout=120, confirmed=True
            )
            if not res.ok:
                return {
                    "healthy": False,
                    "reason": f"applying the {comp} service failed",
                    "output_tail": cloud.tail(res),
                }
            ok, message = await self._wait_revision(rev)
            if not ok:
                return {
                    "healthy": False,
                    "reason": f"{comp} revision {rev} is not ready: {message}",
                    "revisions": revisions,
                    "services": await self.status(),
                }
        public = await self._expose()
        healthy = await cloud.wait_http(self.env.url, 120)
        return {
            "healthy": healthy,
            "revisions": revisions,
            "traffic": await self.traffic(),
            "services": await self.status(),
            "public": public,
            "target": target["target"],
            "manifest": self.workspace.relative(manifest),
            **({} if healthy else {"reason": f"{self.env.url} did not answer /healthz"}),
        }

    async def _expose(self) -> str:
        """``port-forward``: a managed kubectl port-forward of the Kourier gateway on 127.0.0.1:public_port
        (restarted on every deploy; stopped by env_down). ``loadbalancer``: Kourier's own LoadBalancer."""
        self._stop_forward()
        port = str(self.cfg["public_port"])
        if self.cfg.get("expose") != "port-forward":
            return f"Kourier gateway; {self.env.url}"
        if self.procs is None:
            raise SDLCError("port-forward exposure needs the server's process manager")
        self.procs.start(
            self._forward_name(),
            [
                "kubectl",
                "--context",
                self.cfg["context"],
                "-n",
                "kourier-system",
                "port-forward",
                "--address",
                "127.0.0.1",
                "svc/kourier",
                f"{port}:80",
            ],
            cwd=self.workspace.project_dir(self.project.slug),
            url=self.env.url,
        )
        return f"port-forward 127.0.0.1:{port} -> kourier-system/svc/kourier"

    async def logs(self, service: str | None, lines: int) -> list[str]:
        out: list[str] = []
        for comp in [service] if service else [*cloud.components(self.project), "db"]:
            if comp == "db":
                res = await self.kubectl("logs", *self._ns(), "statefulset/db", f"--tail={lines}", timeout=60)
            else:
                res = await self.kubectl(
                    "logs",
                    *self._ns(),
                    "-l",
                    f"app.kubernetes.io/component={comp}",
                    "-c",
                    comp,
                    f"--tail={lines}",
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
        else:
            # Knative has no "stopped" state: remove the services (their revisions go with them), keep the
            # namespace, settings and the database volume, and stop the database.
            res = await self.kubectl(
                "delete", "ksvc", "--all", *self._ns(), "--wait=true", timeout=300, confirmed=True
            )
            if res.ok:
                res = await self.kubectl(
                    "scale", *self._ns(), "statefulset/db", "--replicas=0", confirmed=True
                )
        return {
            "ok": res.ok,
            "env": self.env.name,
            "volumes_removed": remove_volumes,
            "output_tail": cloud.tail(res),
        }
