"""Where the monitoring stack runs for each provider, what it scrapes, and the uptime probes.

The stack (Prometheus, Alertmanager, Grafana and the Prometheus blackbox exporter) always runs *next to* the
application, so metrics never leave the environment's network and no metrics endpoint is exposed:

``compose``
    Docker Compose on this machine, joined to the app network (``APP_NETWORK``). The backend is found with DNS
    service discovery (``backend`` resolves to every backend container, both colors under blue-green).

``ssh-vm``
    The same compose stack on the remote Docker host, started over SSH and joined to the app network there.
    Prometheus, Grafana and Alertmanager listen on the host's 127.0.0.1 only; this server reaches them with
    a managed ``ssh -N -L`` tunnel on the same local ports as a local stack (so metrics_snapshot, slo_report
    and alert tools work unchanged). No port is opened on the host.

``k8s`` and ``knative``
    Kubernetes Deployments in the environment's namespace, configured from the same generated files
    (ConfigMaps; receiver secrets as a Secret). Prometheus discovers the backend pods through the Kubernetes
    API with its own ServiceAccount (read-only on pods in that namespace) and scrapes their ``:8000/metrics``
    directly: every replica, every track (stable, canary, blue, green). This server reaches the UIs through
    managed ``kubectl port-forward`` processes on 127.0.0.1. Knative revisions carry the same pod labels, so
    the same discovery finds them (while they are scaled up: a revision scaled to zero has no pods to scrape).

``aws-ecs``, ``azure-aca``, ``gcp-cloudrun``
    Not offered: a managed platform has its own monitoring (CloudWatch Container Insights, Azure Monitor,
    Cloud Monitoring), and running Prometheus next to it would need infrastructure in the cloud account.
    ``require_supported`` refuses them with that explanation.

Uptime: the blackbox exporter probes every environment's public URL and its ``/healthz`` (job ``uptime``,
label ``env``); ``UptimeProbeFailed`` fires after a minute of failed probes, and the Grafana dashboard has an
uptime panel. URLs on 127.0.0.1 are probed as ``host.docker.internal`` from a local stack; a k8s stack also
probes the in-cluster ``public`` Service, a knative stack its public Knative Service's cluster-local address,
and a remote stack skips other environments' local-only URLs."""

from __future__ import annotations

import asyncio
import urllib.parse
from typing import TYPE_CHECKING, Any

import yaml

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.runner import Runner
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import Environment, Project

if TYPE_CHECKING:
    from sdlc_forge.core.processes import ProcessManager

BLACKBOX_IMAGE = "prom/blackbox-exporter:v0.29.1"
#: providers the monitoring stack runs next to (see the module docstring)
SUPPORTED = ("compose", "ssh-vm", "k8s", "knative")
_PLATFORM_MONITORING = {
    "aws-ecs": "CloudWatch Container Insights and CloudWatch alarms",
    "azure-aca": "Azure Monitor (Container Apps metrics, Log Analytics) and its alert rules",
    "gcp-cloudrun": "Cloud Monitoring (Cloud Run metrics) and its alerting policies",
}
PART_OF = "sdlc-forge-monitoring"
_LOCAL = ("127.0.0.1", "localhost", "::1", "[::1]")


def require_supported(env: Environment) -> None:
    if env.provider in SUPPORTED:
        return
    platform = _PLATFORM_MONITORING.get(env.provider, "the platform's own monitoring")
    raise SDLCError(
        f"{env.name} runs on {env.provider}: the Prometheus/Grafana stack runs next to "
        f"{', '.join(SUPPORTED)} environments only. Use {platform}; the backend's /metrics endpoint and "
        "the uptime probes of a compose/k8s monitoring stack (which also probe this environment's URL) still "
        "work."
    )


def kube_cfg(env: Environment) -> dict[str, Any]:
    """Namespace and context of a k8s or knative environment."""
    key = "knative" if env.provider == "knative" else "k8s"
    return dict((env.config or {}).get(key) or {})


def _in_cluster(env: Environment) -> bool:
    return env.provider in ("k8s", "knative")


def blackbox_config() -> dict[str, Any]:
    return {
        "modules": {
            "http_2xx": {
                "prober": "http",
                "timeout": "5s",
                "http": {"valid_status_codes": [], "follow_redirects": True, "preferred_ip_protocol": "ip4"},
            }
        }
    }


def _local_url(url: str) -> bool:
    return urllib.parse.urlsplit(url).hostname in _LOCAL


def _as_seen_from_docker(url: str) -> str:
    u = urllib.parse.urlsplit(url)
    if u.hostname not in _LOCAL:
        return url
    netloc = "host.docker.internal" + (f":{u.port}" if u.port else "")
    return str(urllib.parse.urlunsplit((u.scheme, netloc, u.path, u.query, "")))


def _default_url(env: Environment) -> str | None:
    """A compose environment without a URL yet publishes on 127.0.0.1 (the URL is set when it is rendered)."""
    if env.provider != "compose":
        return None
    from sdlc_forge.services import containers

    port = ((env.config or {}).get("values") or {}).get("PUBLIC_PORT") or containers.ENV_PORTS.get(
        env.name, 8090
    )
    return f"http://127.0.0.1:{port}"


def uptime_targets(project: Project, stack_env: Environment) -> list[dict[str, Any]]:
    """Static target groups for the ``uptime`` job: each environment's URL and /healthz."""
    remote = stack_env.provider == "ssh-vm"
    groups = []
    for e in sorted(project.environments, key=lambda x: x.promotion_order):
        if e.name == "dev":
            continue
        url = e.url or _default_url(e)
        ns = kube_cfg(e).get("namespace") if e.provider == "knative" and e.id == stack_env.id else None
        if ns:
            # the stack's own Knative environment, through its cluster-local route (the gateway routes by
            # host name and wakes a revision scaled to zero); known before the first deploy sets e.url
            from sdlc_forge.services import containers

            public = "frontend" if "frontend" in containers.surfaces(project) else "backend"
            base = f"http://{public}.{ns}.svc.cluster.local"
            groups.append({"targets": [base + "/", base + "/healthz"], "labels": {"env": e.name}})
            continue
        if not url:
            continue
        if remote and _local_url(url) and e.id != stack_env.id:
            continue  # this machine's 127.0.0.1 is not reachable from the remote host
        if e.provider == "k8s" and e.id == stack_env.id and stack_env.provider == "k8s":
            ns = ((e.config or {}).get("k8s") or {}).get("namespace")
            port = ((e.config or {}).get("k8s") or {}).get("public_port")
            base = f"http://public.{ns}.svc:{port}" if ns and port else url
        elif remote:
            base = url
        else:
            base = _as_seen_from_docker(url)
        base = base.rstrip("/")
        groups.append({"targets": [base + "/", base + "/healthz"], "labels": {"env": e.name}})
    return groups


def uptime_job(project: Project, stack_env: Environment) -> dict[str, Any]:
    return {
        "job_name": "uptime",
        "metrics_path": "/probe",
        "params": {"module": ["http_2xx"]},
        "scrape_interval": "15s",
        "static_configs": uptime_targets(project, stack_env),
        "relabel_configs": [
            {"source_labels": ["__address__"], "target_label": "__param_target"},
            {"source_labels": ["__param_target"], "target_label": "instance"},
            {"target_label": "__address__", "replacement": "blackbox:9115"},
        ],
    }


def backend_job(env: Environment) -> dict[str, Any]:
    if _in_cluster(env):
        ns = kube_cfg(env).get("namespace")
        return {
            "job_name": "backend",
            "kubernetes_sd_configs": [{"role": "pod", "namespaces": {"names": [ns]}}],
            "relabel_configs": [
                {
                    "source_labels": ["__meta_kubernetes_pod_label_app_kubernetes_io_component"],
                    "regex": "backend",
                    "action": "keep",
                },
                {"source_labels": ["__meta_kubernetes_pod_phase"], "regex": "Running", "action": "keep"},
                {
                    "source_labels": ["__meta_kubernetes_pod_ip"],
                    "regex": "(.+)",
                    "target_label": "__address__",
                    "replacement": "$1:8000",
                },
                {"source_labels": ["__meta_kubernetes_pod_name"], "target_label": "pod"},
                {"source_labels": ["__meta_kubernetes_pod_label_sdlc_forge_track"], "target_label": "track"},
            ],
        }
    # compose / ssh-vm: every container answering to "backend" on the app network (both blue-green colors)
    return {
        "job_name": "backend",
        "metrics_path": "/metrics",
        "dns_sd_configs": [{"names": ["backend"], "type": "A", "port": 8000, "refresh_interval": "15s"}],
    }


def prometheus_config(project: Project, env: Environment) -> dict[str, Any]:
    return {
        "global": {
            "scrape_interval": "15s",
            "evaluation_interval": "15s",
            "external_labels": {"env": env.name},
        },
        "rule_files": ["/etc/prometheus/alerts.yml"],
        "alerting": {"alertmanagers": [{"static_configs": [{"targets": ["alertmanager:9093"]}]}]},
        "scrape_configs": [
            backend_job(env),
            uptime_job(project, env),
            {"job_name": "blackbox", "static_configs": [{"targets": ["blackbox:9115"]}]},
            {"job_name": "prometheus", "static_configs": [{"targets": ["localhost:9090"]}]},
        ],
    }


def uptime_rule() -> dict[str, Any]:
    return {
        "alert": "UptimeProbeFailed",
        "expr": 'probe_success{job="uptime"} == 0',
        "for": "1m",
        "labels": {"severity": "page"},
        "annotations": {"summary": "{{ $labels.env }}: {{ $labels.instance }} does not answer with 2xx"},
    }


# ---- local ports to the stack: kubectl port-forward (k8s) and ssh -L (ssh-vm) ----------------------

#: set by the app at start-up (the same process manager the k8s provider uses)
procs: ProcessManager | None = None


def _forward_name(project: Project, env: Environment) -> str:
    return f"monitoring-{project.slug}-{env.name}"


def stop_forwards(project: Project, env: Environment) -> None:
    if procs is None:
        return
    for proc in list(procs.procs.values()):
        if proc.name.startswith(_forward_name(project, env)) and proc.popen.poll() is None:
            procs.stop(proc.id)


def _need_procs() -> ProcessManager:
    if procs is None:
        raise SDLCError("monitoring of remote environments needs the server's process manager")
    return procs


# ---- ssh-vm: the compose stack on the remote host -------------------------------------------------------


def ssh_files(workspace: Workspace, project: Project, env: Environment) -> list[str]:
    """Project-relative files the remote stack needs (compose file, configs, receiver secrets)."""
    root = workspace.project_dir(project.slug)
    out = [f"deploy/compose.observability.{env.name}.yaml"]
    for base in (
        f"deploy/observability/prometheus/{env.name}",
        "deploy/observability/blackbox",
        "deploy/observability/grafana",
        f"deploy/observability/alertmanager/{env.name}",
    ):
        folder = root / base
        if folder.is_dir():
            out += sorted(p.relative_to(root).as_posix() for p in folder.rglob("*") if p.is_file())
    return out


async def ssh_stack(
    workspace: Workspace,
    runner: Runner,
    project: Project,
    env: Environment,
    action: str,
    ports: tuple[int, int, int],
) -> dict[str, Any]:
    from sdlc_forge.services import sshremote

    words = [
        "docker",
        "compose",
        "-p",
        f"{project.slug}-{env.name}-observability",
        "-f",
        f"compose.observability.{env.name}.yaml",
        "--env-file",
        f"{env.name}.env",
    ]
    if action == "down":
        stop_forwards(project, env)
        res = await sshremote.run(runner, workspace, project, env, [*words, "down", "--remove-orphans"])
        return {"ok": res.ok, "output_tail": (res.stdout + res.stderr).strip().splitlines()[-12:]}
    await sshremote.sync(runner, workspace, project, env)  # compose files and the env file
    files = ssh_files(workspace, project, env)
    dirs = sorted(
        {f.removeprefix("deploy/").rsplit("/", 1)[0] for f in files if "/" in f.removeprefix("deploy/")}
    )
    if dirs:
        await sshremote.run(runner, workspace, project, env, ["mkdir", "-p", *dirs], timeout=60)
    for rel in files:
        sent = await sshremote.put(runner, workspace, project, env, rel, rel.removeprefix("deploy/"))
        if not sent.ok:
            raise SDLCError(
                f"copying {rel} to the host failed: {(sent.stderr or sent.stdout).strip()[-300:]}"
            )
    await sshremote.run(
        runner, workspace, project, env, ["chmod", "-R", "go-rwx", f"observability/alertmanager/{env.name}"]
    )
    res = await sshremote.run(runner, workspace, project, env, [*words, "up", "-d", "--remove-orphans"])
    out: dict[str, Any] = {"ok": res.ok, "output_tail": (res.stdout + res.stderr).strip().splitlines()[-12:]}
    if res.ok:
        out["tunnel"] = start_ssh_tunnel(workspace, project, env, ports)
    return out


def start_ssh_tunnel(
    workspace: Workspace, project: Project, env: Environment, ports: tuple[int, int, int]
) -> str:
    from sdlc_forge.services import sshremote

    pm = _need_procs()
    stop_forwards(project, env)
    cfg = sshremote.ssh_config(env)
    forwards: list[str] = []
    for port in ports:
        forwards += ["-L", f"127.0.0.1:{port}:127.0.0.1:{port}"]
    pm.start(
        _forward_name(project, env),
        [
            "ssh",
            *sshremote._options(workspace, project, cfg),
            "-o",
            "ExitOnForwardFailure=yes",
            "-N",
            *forwards,
            "-p",
            str(cfg.get("port", 22)),
            "--",
            cfg["host"],
        ],
        cwd=workspace.project_dir(project.slug),
    )
    return f"ssh -L on 127.0.0.1:{','.join(str(p) for p in ports)} -> {cfg['host']}"


# ---- k8s: the stack as Deployments in the namespace -------------------------------------------------


def _labels(component: str) -> dict[str, str]:
    return {
        "app.kubernetes.io/component": component,
        "app.kubernetes.io/part-of": PART_OF,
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


def _deploy(
    ns: str,
    name: str,
    image: str,
    args: list[str],
    port: int,
    uid: int,
    mounts: list[tuple[str, str, dict[str, Any]]],
    *,
    sa: str | None = None,
    env: list[dict[str, Any]] | None = None,
    ready: str = "/",
) -> list[dict[str, Any]]:
    volumes = [{"name": v, **src} for v, _, src in mounts]
    container: dict[str, Any] = {
        "name": name,
        "image": image,
        "args": args,
        "ports": [{"containerPort": port}],
        "readinessProbe": {"httpGet": {"path": ready, "port": port}, "periodSeconds": 5},
        "securityContext": _hardened(uid),
        "volumeMounts": [{"name": v, "mountPath": path} for v, path, _ in mounts],
        "resources": {"requests": {"cpu": "20m", "memory": "64Mi"}, "limits": {"memory": "512Mi"}},
    }
    if env:
        container["env"] = env
    spec: dict[str, Any] = {
        "containers": [container],
        "volumes": volumes,
        "automountServiceAccountToken": sa is not None,
        "securityContext": {"fsGroup": uid},
    }
    if sa:
        spec["serviceAccountName"] = sa
    return [
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": name, "namespace": ns, "labels": _labels(name)},
            "spec": {
                "replicas": 1,
                "selector": {"matchLabels": _labels(name)},
                "template": {"metadata": {"labels": _labels(name)}, "spec": spec},
            },
        },
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": name, "namespace": ns, "labels": _labels(name)},
            "spec": {"selector": _labels(name), "ports": [{"port": port, "targetPort": port}]},
        },
    ]


def _cm(ns: str, name: str, files: dict[str, str]) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": name, "namespace": ns, "labels": _labels(name)},
        "data": files,
    }


def k8s_manifests(
    workspace: Workspace, project: Project, env: Environment, images: dict[str, str]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """(plain manifests, the Secret with Alertmanager's config and receiver secrets + Grafana's password)."""
    ns = str(kube_cfg(env).get("namespace") or "")
    obs = workspace.project_path(project.slug, "deploy/observability")

    def read(rel: str) -> str:
        return (obs / rel).read_text(encoding="utf-8")

    dashboards = {
        p.name: p.read_text(encoding="utf-8") for p in sorted((obs / "grafana/dashboards").glob("*.json"))
    }
    docs: list[dict[str, Any]] = [
        {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": {"name": "prometheus", "namespace": ns}},
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "Role",
            "metadata": {"name": "prometheus-discovery", "namespace": ns},
            "rules": [{"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "list", "watch"]}],
        },
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "RoleBinding",
            "metadata": {"name": "prometheus-discovery", "namespace": ns},
            "roleRef": {
                "apiGroup": "rbac.authorization.k8s.io",
                "kind": "Role",
                "name": "prometheus-discovery",
            },
            "subjects": [{"kind": "ServiceAccount", "name": "prometheus", "namespace": ns}],
        },
        _cm(
            ns,
            "monitoring-prometheus",
            {
                "prometheus.yml": read(f"prometheus/{env.name}/prometheus.yml"),
                "alerts.yml": read(f"prometheus/{env.name}/alerts.yml"),
            },
        ),
        _cm(ns, "monitoring-blackbox", {"blackbox.yml": read("blackbox/blackbox.yml")}),
        _cm(
            ns,
            "monitoring-grafana-provisioning",
            {
                "datasource.yml": read("grafana/provisioning/datasources/prometheus.yml"),
                "dashboards.yml": read("grafana/provisioning/dashboards/sdlc-forge.yml"),
            },
        ),
        _cm(ns, "monitoring-grafana-dashboards", dashboards),
    ]
    empty: dict[str, Any] = {"emptyDir": {}}
    docs += _deploy(
        ns,
        "prometheus",
        images["prometheus"],
        [
            "--config.file=/etc/prometheus/prometheus.yml",
            "--storage.tsdb.path=/prometheus",
            "--storage.tsdb.retention.time=15d",
            "--web.enable-lifecycle",
        ],
        9090,
        65534,
        [
            ("config", "/etc/prometheus", {"configMap": {"name": "monitoring-prometheus"}}),
            ("data", "/prometheus", empty),
        ],
        sa="prometheus",
        ready="/-/ready",
    )
    docs += _deploy(
        ns,
        "blackbox",
        BLACKBOX_IMAGE,
        ["--config.file=/etc/blackbox/blackbox.yml"],
        9115,
        65534,
        [("config", "/etc/blackbox", {"configMap": {"name": "monitoring-blackbox"}})],
        ready="/-/healthy",
    )
    docs += _deploy(
        ns,
        "alertmanager",
        images["alertmanager"],
        ["--config.file=/etc/alertmanager/alertmanager.yml", "--storage.path=/alertmanager"],
        9093,
        65534,
        [
            ("config", "/etc/alertmanager", {"secret": {"secretName": "monitoring-alertmanager"}}),
            ("data", "/alertmanager", empty),
        ],
        ready="/-/ready",
    )
    docs += _deploy(
        ns,
        "grafana",
        images["grafana"],
        [],
        3000,
        472,
        [
            ("provisioning", "/etc/grafana/provisioning", {"emptyDir": {}}),
            ("data", "/var/lib/grafana", empty),
            (
                "dashboards",
                "/var/lib/grafana/dashboards",
                {"configMap": {"name": "monitoring-grafana-dashboards"}},
            ),
            (
                "provisioning-files",
                "/etc/grafana/provisioning/datasources",
                {
                    "configMap": {
                        "name": "monitoring-grafana-provisioning",
                        "items": [{"key": "datasource.yml", "path": "prometheus.yml"}],
                    }
                },
            ),
            (
                "dashboard-provider",
                "/etc/grafana/provisioning/dashboards",
                {
                    "configMap": {
                        "name": "monitoring-grafana-provisioning",
                        "items": [{"key": "dashboards.yml", "path": "sdlc-forge.yml"}],
                    }
                },
            ),
            ("tmp", "/tmp", {"emptyDir": {}}),  # noqa: S108 - an emptyDir inside the pod
        ],
        env=[
            {"name": "GF_SECURITY_ADMIN_USER", "value": "admin"},
            {
                "name": "GF_SECURITY_ADMIN_PASSWORD",
                "valueFrom": {"secretKeyRef": {"name": "monitoring-grafana", "key": "password"}},
            },
            {"name": "GF_PATHS_LOGS", "value": "/tmp/grafana-logs"},  # noqa: S108 - an emptyDir
            {"name": "GF_AUTH_ANONYMOUS_ENABLED", "value": "true"},
            {"name": "GF_AUTH_ANONYMOUS_ORG_ROLE", "value": "Viewer"},
            {"name": "GF_USERS_ALLOW_SIGN_UP", "value": "false"},
            {"name": "GF_ANALYTICS_REPORTING_ENABLED", "value": "false"},
            {"name": "GF_ANALYTICS_CHECK_FOR_UPDATES", "value": "false"},
            {
                "name": "GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH",
                "value": "/var/lib/grafana/dashboards/service-red.json",
            },
        ],
        ready="/api/health",
    )
    am_dir = obs / "alertmanager" / env.name
    am_files: dict[str, str] = {"alertmanager.yml": (am_dir / "alertmanager.yml").read_text(encoding="utf-8")}
    items = [{"key": "alertmanager.yml", "path": "alertmanager.yml"}]
    for f in sorted((am_dir / "secrets").glob("*")) if (am_dir / "secrets").is_dir() else []:
        key = f"secret-{f.name}"
        am_files[key] = f.read_text(encoding="utf-8")
        items.append({"key": key, "path": f"secrets/{f.name}"})
    for d in docs:
        if d["kind"] == "Deployment" and d["metadata"]["name"] == "alertmanager":
            d["spec"]["template"]["spec"]["volumes"][0]["secret"]["items"] = items
    secret = {"am": am_files}
    return docs, secret


def _secret_doc(ns: str, name: str, data: dict[str, str]) -> bytes:
    text: str = yaml.safe_dump(
        {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "Opaque",
            "metadata": {"name": name, "namespace": ns, "labels": _labels(name)},
            "stringData": data,
        }
    )
    return text.encode()


async def k8s_stack(
    workspace: Workspace,
    runner: Runner,
    project: Project,
    env: Environment,
    action: str,
    images: dict[str, str],
    grafana_password: str,
    ports: tuple[int, int, int],
) -> dict[str, Any]:
    cfg = kube_cfg(env)
    ns, ctx = cfg.get("namespace"), cfg.get("context")
    if not ns or not ctx:
        configure = "env_knative_configure" if env.provider == "knative" else "env_k8s_configure"
        raise SDLCError(f"{env.name} has no Kubernetes context; run {configure} first")
    cwd = workspace.project_dir(project.slug)

    async def kubectl(
        *args: str, stdin: bytes | None = None, confirmed: bool = False, timeout: float = 300
    ) -> Any:
        return await runner.run(
            ["kubectl", "--context", ctx, "-n", ns, *args],
            cwd=cwd,
            timeout=timeout,
            stdin=stdin,
            confirmed=confirmed,
        )

    if action == "down":
        stop_forwards(project, env)
        res = await kubectl(
            "delete",
            "deployment,service,configmap,secret",
            "-l",
            f"app.kubernetes.io/part-of={PART_OF}",
            "--ignore-not-found",
            confirmed=True,
        )
        return {"ok": res.ok, "output_tail": (res.stdout + res.stderr).strip().splitlines()[-12:]}
    docs, secret = k8s_manifests(workspace, project, env, images)
    for payload in (
        _secret_doc(ns, "monitoring-alertmanager", secret["am"]),
        _secret_doc(ns, "monitoring-grafana", {"password": grafana_password}),
        yaml.safe_dump_all(docs, sort_keys=False, width=1000).encode(),
    ):
        res = await kubectl("apply", "-f", "-", stdin=payload, confirmed=True)
        if not res.ok:
            return {"ok": False, "output_tail": (res.stdout + res.stderr).strip().splitlines()[-12:]}
    # configuration changes need new pods (ConfigMaps are read at start)
    await kubectl(
        "rollout", "restart", "deployment", "-l", f"app.kubernetes.io/part-of={PART_OF}", confirmed=True
    )
    for name in ("prometheus", "blackbox", "alertmanager", "grafana"):
        ro = await kubectl("rollout", "status", f"deployment/{name}", "--timeout=240s", timeout=270)
        if not ro.ok:
            return {
                "ok": False,
                "reason": f"{name} did not start",
                "output_tail": (ro.stdout + ro.stderr).strip().splitlines()[-12:],
            }
    pm = _need_procs()
    stop_forwards(project, env)
    for name, local, remote in zip(
        ("prometheus", "grafana", "alertmanager"), ports, (9090, 3000, 9093), strict=True
    ):
        pm.start(
            f"{_forward_name(project, env)}-{name}",
            [
                "kubectl",
                "--context",
                ctx,
                "-n",
                ns,
                "port-forward",
                "--address",
                "127.0.0.1",
                f"svc/{name}",
                f"{local}:{remote}",
            ],
            cwd=cwd,
            url=f"http://127.0.0.1:{local}",
        )
    await asyncio.sleep(2)
    return {"ok": True, "forwards": [f"127.0.0.1:{p}" for p in ports]}
