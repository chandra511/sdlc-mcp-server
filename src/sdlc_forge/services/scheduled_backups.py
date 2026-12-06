"""Scheduled database backups next to remote environments (``backup_schedule`` / ``backup_up``).

* **compose** (this machine): a sidecar service in ``deploy/compose.backup.yaml`` (``ops.backup_schedule``)
  writes dumps into the project's ``.sdlc/backups``.
* **ssh-vm**: the same sidecar runs with Docker Compose on the host, joined to the app network; dumps go to
  ``<remote_dir>/backups`` on the host.
* **k8s / knative**: a CronJob in the environment's namespace runs ``pg_dump`` against the ``db`` Service into
  a PersistentVolumeClaim (``db-backups``) and deletes dumps older than ``keep_days``.

When off-site backups are configured (``offsite_configure``) and the bucket is reachable from the target, each
new dump is copied there too (rclone, with the same retention). A bucket on this machine (the managed MinIO or
a ``localhost`` endpoint) is reachable from Docker Desktop's Kubernetes through ``host.docker.internal``, but
not from an SSH host: there the dumps stay on the host, and ``db_backup_env`` (run from here) still copies its
dumps off-site.
"""

from __future__ import annotations

import urllib.parse
from typing import Any

import yaml

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.runner import Runner
from sdlc_forge.core.vault import Vault
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import Environment, Project

POSTGRES_IMAGE = "postgres:16-alpine"
PART_OF = "sdlc-forge-backups"
CRONJOB = "db-backup"
PVC = "db-backups"
OFFSITE_SECRET = "db-backup-offsite"  # noqa: S105 - a Secret's name
SUPPORTED = ("compose", "ssh-vm", "k8s", "knative")
_LOCAL = ("127.0.0.1", "localhost", "::1", "[::1]")


def require_supported(env: Environment) -> None:
    if env.provider not in SUPPORTED:
        raise SDLCError(
            f"scheduled backups run next to compose, ssh-vm, k8s and knative environments; {env.name} uses "
            f"{env.provider}, whose managed database has the platform's own automated backups (db_backup_env "
            "still takes a dump on demand)"
        )


def dump_script(*, compose: bool, loop: bool) -> str:
    """pg_dump into /backups/<env>-<UTC stamp>.dump (written as .part, then renamed), then retention.
    ``compose`` doubles the ``$`` signs (compose interpolates single ones); ``loop`` repeats every
    INTERVAL_SECONDS (a sidecar) instead of running once (a CronJob, which must fail when the dump fails)."""
    d = "$$" if compose else "$"
    name = f"f=/backups/{d}{{ENVIRONMENT}}-{d}(date -u +%Y%m%d-%H%M%S).dump"
    dump = f'pg_dump -h db -U "{d}{{POSTGRES_USER}}" -d "{d}{{POSTGRES_DB}}" -Fc -f "{d}f.part"'
    keep = f'mv "{d}f.part" "{d}f"; echo "backup ok {d}f"'
    drop = f"rm -f \"{d}f.part\"; echo 'backup FAILED'"
    prune = f'find /backups -maxdepth 1 -name "{d}{{ENVIRONMENT}}-*.dump" -mtime +{d}{{KEEP_DAYS}} -delete'
    if loop:
        return (
            f"set -eu; mkdir -p /backups; while true; do {name}; if {dump}; then {keep}; else {drop}; fi; "
            f"{prune}; sleep {d}{{INTERVAL_SECONDS}}; done"
        )
    return f"set -eu; {name}; {dump} || {{ {drop}; exit 1; }}; {keep}; {prune}"


def cron_schedule(interval_hours: int) -> str:
    """Every N hours (N divides 24) or every N days (N*24 hours, N up to 7), at minute 17."""
    if interval_hours < 24 and 24 % interval_hours == 0:
        return "17 * * * *" if interval_hours == 1 else f"17 */{interval_hours} * * *"
    if interval_hours % 24 == 0 and interval_hours // 24 <= 7:
        days = interval_hours // 24
        return "17 3 * * *" if days == 1 else f"17 3 */{days} * *"
    raise SDLCError(
        "on Kubernetes interval_hours must divide 24 (1, 2, 3, 4, 6, 8, 12) or be whole days (24-168), "
        "because the CronJob runs at fixed hours"
    )


# ---- off-site from the target ---------------------------------------------------------------------------


def target_endpoint(cfg: dict[str, Any], env: Environment) -> str | None:
    """The off-site endpoint as seen from the target, or None when the target cannot reach it."""
    from sdlc_forge.services import offsite

    local = f"http://127.0.0.1:{offsite.MINIO_PORTS[0]}" if cfg.get("managed") else str(cfg["endpoint"])
    u = urllib.parse.urlsplit(local)
    if u.hostname not in _LOCAL:
        return local  # a real bucket: reachable from anywhere with network access
    if env.provider in ("k8s", "knative") and _docker_desktop(env):
        netloc = "host.docker.internal" + (f":{u.port}" if u.port else "")
        return str(urllib.parse.urlunsplit((u.scheme, netloc, u.path, "", "")))
    return None


def _docker_desktop(env: Environment) -> bool:
    from sdlc_forge.services import monitoring

    return monitoring.kube_cfg(env).get("context") == "docker-desktop"


def _rclone_script(cfg: dict[str, Any], env_name: str, *, compose: bool, loop: bool) -> str:
    from sdlc_forge.services import offsite

    target = offsite.remote_dir(cfg, env_name)
    copy = (
        f'rclone copy /backups {target} --max-depth 1 --include "{env_name}-*.dump" && '
        f'rclone delete {target} --min-age {cfg["keep_days"]}d --include "{env_name}-*.dump"'
    )
    return f"while true; do {copy}; sleep 300; done" if loop else f"set -eu; {copy}"


# ---- ssh-vm: the sidecar on the host --------------------------------------------------------------------


def ssh_file(env_name: str) -> str:
    return f"compose.backup.{env_name}.yaml"


def ssh_compose(env: Environment, interval_hours: int, keep_days: int) -> tuple[dict[str, Any], bool]:
    """(the compose document for the host, whether it copies dumps off-site)."""
    from sdlc_forge.services import offsite

    doc: dict[str, Any] = {
        "services": {
            "backup": {
                "image": POSTGRES_IMAGE,
                "entrypoint": ["sh", "-c", dump_script(compose=True, loop=True)],
                "environment": {
                    "ENVIRONMENT": "${ENVIRONMENT:?}",
                    "POSTGRES_USER": "${POSTGRES_USER:?}",
                    "POSTGRES_DB": "${POSTGRES_DB:?}",
                    "PGPASSWORD": "${POSTGRES_PASSWORD:?}",
                    "INTERVAL_SECONDS": str(interval_hours * 3600),
                    "KEEP_DAYS": str(keep_days),
                },
                "volumes": ["./backups:/backups"],
                "networks": ["app"],
                "restart": "unless-stopped",
                "security_opt": ["no-new-privileges:true"],
            }
        },
        "networks": {"app": {"external": True, "name": "${APP_NETWORK:?render the environment first}"}},
    }
    cfg = offsite.config(env)
    endpoint = target_endpoint(cfg, env) if cfg else None
    if cfg and endpoint:
        renv = offsite.rclone_env(
            cfg, "${OFFSITE_ACCESS_KEY:?run offsite_configure}", "${OFFSITE_SECRET_KEY:?}"
        )
        renv["RCLONE_CONFIG_OFF_ENDPOINT"] = endpoint
        doc["services"]["offsite"] = {
            "image": offsite.RCLONE_IMAGE,
            "entrypoint": ["sh", "-c", _rclone_script(cfg, env.name, compose=True, loop=True)],
            "environment": renv,
            "volumes": ["./backups:/backups:ro"],
            "restart": "unless-stopped",
            "security_opt": ["no-new-privileges:true"],
        }
    return doc, bool(cfg and endpoint)


async def ssh_stack(
    workspace: Workspace, runner: Runner, project: Project, env: Environment, action: str
) -> dict[str, Any]:
    from sdlc_forge.services import sshremote

    words = [
        "docker",
        "compose",
        "-p",
        f"{project.slug}-{env.name}-backup",
        "-f",
        ssh_file(env.name),
        "--env-file",
        f"{env.name}.env",
    ]
    if action == "down":
        res = await sshremote.run(runner, workspace, project, env, [*words, "down", "--remove-orphans"])
        return {"ok": res.ok, "output_tail": (res.stdout + res.stderr).strip().splitlines()[-12:]}
    rel = f"deploy/{ssh_file(env.name)}"
    if not workspace.project_path(project.slug, rel).is_file():
        raise SDLCError(f"{rel} is missing; run backup_schedule for {env.name} first")
    folder = sshremote.remote_dir(project, env)
    mk = await sshremote.run(runner, workspace, project, env, ["mkdir", "-p", folder], cd=False, timeout=60)
    if not mk.ok:
        host = sshremote.ssh_config(env)["host"]
        raise SDLCError(f"cannot reach {host} over SSH: {(mk.stderr or mk.stdout).strip()[-300:]}")
    for local, name in ((rel, ssh_file(env.name)), (f"deploy/env/{env.name}.env", f"{env.name}.env")):
        sent = await sshremote.put(runner, workspace, project, env, local, name)
        if not sent.ok:
            raise SDLCError(
                f"copying {local} to the host failed: {(sent.stderr or sent.stdout).strip()[-300:]}"
            )
    await sshremote.run(runner, workspace, project, env, ["chmod", "600", f"{env.name}.env"], timeout=60)
    await sshremote.run(runner, workspace, project, env, ["mkdir", "-p", "backups"], timeout=60)
    await sshremote.run(runner, workspace, project, env, ["chmod", "700", "backups"], timeout=60)
    res = await sshremote.run(runner, workspace, project, env, [*words, "up", "-d", "--remove-orphans"])
    return {
        "ok": res.ok,
        "dumps": f"{sshremote.remote_dir(project, env)}/backups on {sshremote.ssh_config(env)['host']}",
        "output_tail": (res.stdout + res.stderr).strip().splitlines()[-12:],
    }


# ---- k8s / knative: a CronJob in the namespace ----------------------------------------------------------


def _labels(component: str) -> dict[str, str]:
    return {
        "app.kubernetes.io/component": component,
        "app.kubernetes.io/part-of": PART_OF,
        "app.kubernetes.io/managed-by": "sdlc-forge",
    }


def _hardened() -> dict[str, Any]:
    return {
        "runAsNonRoot": True,
        "runAsUser": 70,  # postgres in the alpine image
        "runAsGroup": 70,
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"]},
        "seccompProfile": {"type": "RuntimeDefault"},
    }


def k8s_documents(
    env: Environment, interval_hours: int, keep_days: int, storage: str = "1Gi"
) -> tuple[list[dict[str, Any]], bool]:
    """(the PVC and CronJob, whether the job copies dumps off-site). The credentials Secret for the off-site
    copy is applied separately and never written to disk."""
    from sdlc_forge.services import monitoring, offsite

    ns = str(monitoring.kube_cfg(env).get("namespace") or "")
    if not ns:
        raise SDLCError(f"{env.name} has no Kubernetes namespace; configure the environment first")

    def from_config(key: str) -> dict[str, Any]:
        return {"name": key, "valueFrom": {"configMapKeyRef": {"name": "app-config", "key": key}}}

    dump: dict[str, Any] = {
        "name": "pg-dump",
        "image": POSTGRES_IMAGE,
        "command": ["sh", "-c", dump_script(compose=False, loop=False)],
        "env": [
            {"name": "ENVIRONMENT", "value": env.name},
            from_config("POSTGRES_USER"),
            from_config("POSTGRES_DB"),
            {
                "name": "PGPASSWORD",
                "valueFrom": {"secretKeyRef": {"name": "app-secrets", "key": "POSTGRES_PASSWORD"}},
            },
            {"name": "KEEP_DAYS", "value": str(keep_days)},
        ],
        "securityContext": _hardened(),
        "volumeMounts": [
            {"name": "backups", "mountPath": "/backups"},
            {"name": "tmp", "mountPath": "/tmp"},  # noqa: S108 - an emptyDir inside the pod
        ],
        "resources": {"requests": {"cpu": "50m", "memory": "64Mi"}, "limits": {"memory": "256Mi"}},
    }
    cfg = offsite.config(env)
    endpoint = target_endpoint(cfg, env) if cfg else None
    containers = [dump]
    init: list[dict[str, Any]] = []
    if cfg and endpoint:  # dump first (init container), then copy and prune off-site
        renv = offsite.rclone_env(cfg, "", "")
        renv["RCLONE_CONFIG_OFF_ENDPOINT"] = endpoint
        env_list: list[dict[str, Any]] = [
            {"name": k, "value": v} for k, v in renv.items() if not k.endswith(("_KEY_ID", "_ACCESS_KEY"))
        ]
        env_list += [
            {
                "name": "RCLONE_CONFIG_OFF_ACCESS_KEY_ID",
                "valueFrom": {"secretKeyRef": {"name": OFFSITE_SECRET, "key": "access_key"}},
            },
            {
                "name": "RCLONE_CONFIG_OFF_SECRET_ACCESS_KEY",
                "valueFrom": {"secretKeyRef": {"name": OFFSITE_SECRET, "key": "secret_key"}},
            },
            {"name": "HOME", "value": "/tmp"},  # noqa: S108 - rclone's config dir, an emptyDir
        ]
        init = [dump]
        containers = [
            {
                "name": "offsite",
                "image": offsite.RCLONE_IMAGE,
                "command": ["sh", "-c", _rclone_script(cfg, env.name, compose=False, loop=False)],
                "env": env_list,
                "securityContext": _hardened(),
                "volumeMounts": [
                    {"name": "backups", "mountPath": "/backups", "readOnly": True},
                    {"name": "tmp", "mountPath": "/tmp"},  # noqa: S108 - an emptyDir inside the pod
                ],
                "resources": {"requests": {"cpu": "50m", "memory": "64Mi"}, "limits": {"memory": "256Mi"}},
            }
        ]
    pod: dict[str, Any] = {
        "restartPolicy": "Never",
        "automountServiceAccountToken": False,
        "securityContext": {"fsGroup": 70},
        "containers": containers,
        "volumes": [
            {"name": "backups", "persistentVolumeClaim": {"claimName": PVC}},
            {"name": "tmp", "emptyDir": {}},
        ],
    }
    if init:
        pod["initContainers"] = init
    docs: list[dict[str, Any]] = [
        {
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "metadata": {"name": PVC, "namespace": ns, "labels": _labels(PVC)},
            "spec": {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": storage}}},
        },
        {
            "apiVersion": "batch/v1",
            "kind": "CronJob",
            "metadata": {"name": CRONJOB, "namespace": ns, "labels": _labels(CRONJOB)},
            "spec": {
                "schedule": cron_schedule(interval_hours),
                "concurrencyPolicy": "Forbid",
                "successfulJobsHistoryLimit": 3,
                "failedJobsHistoryLimit": 3,
                "jobTemplate": {
                    "spec": {
                        "backoffLimit": 1,
                        "ttlSecondsAfterFinished": 86400,
                        "template": {"metadata": {"labels": _labels(CRONJOB)}, "spec": pod},
                    }
                },
            },
        },
    ]
    return docs, bool(cfg and endpoint)


def k8s_file(env_name: str) -> str:
    return f"deploy/k8s/backup.{env_name}.yaml"


def _secret_doc(ns: str, access_key: str, secret_key: str) -> bytes:
    text: str = yaml.safe_dump(
        {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "Opaque",
            "metadata": {"name": OFFSITE_SECRET, "namespace": ns, "labels": _labels(OFFSITE_SECRET)},
            "stringData": {"access_key": access_key, "secret_key": secret_key},
        }
    )
    return text.encode()


async def k8s_stack(
    s: Any,
    vault: Vault,
    workspace: Workspace,
    runner: Runner,
    project: Project,
    env: Environment,
    action: str,
) -> dict[str, Any]:
    """Apply (up) or delete (down) the CronJob. The PVC and its dumps are kept on down. ``up`` also starts one
    run straight away, like the compose sidecar's first dump, and waits for it."""
    from sdlc_forge.services import monitoring, offsite

    cfg = monitoring.kube_cfg(env)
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

    def tail(res: Any) -> list[str]:
        return [str(line) for line in (res.stdout + res.stderr).strip().splitlines()[-12:]]

    if action == "down":
        res = await kubectl(
            "delete",
            "cronjob,job,secret",
            "-l",
            f"app.kubernetes.io/part-of={PART_OF}",
            "--ignore-not-found",
            confirmed=True,
        )
        return {"ok": res.ok, "kept": f"PersistentVolumeClaim {PVC} (the dumps)", "output_tail": tail(res)}
    path = workspace.project_path(project.slug, k8s_file(env.name))
    if not path.is_file():
        raise SDLCError(f"{k8s_file(env.name)} is missing; run backup_schedule for {env.name} first")
    docs = list(yaml.safe_load_all(path.read_text(encoding="utf-8")))
    uses_offsite = any(
        c.get("name") == "offsite"
        for d in docs
        if d and d.get("kind") == "CronJob"
        for c in d["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"]
    )
    if uses_offsite:
        access, secret = offsite._creds(s, vault, env)
        res = await kubectl("apply", "-f", "-", stdin=_secret_doc(ns, access, secret), confirmed=True)
        if not res.ok:
            return {"ok": False, "output_tail": tail(res)}
    res = await kubectl("apply", "-f", "-", stdin=path.read_bytes(), confirmed=True)
    if not res.ok:
        return {"ok": False, "output_tail": tail(res)}
    job = f"{CRONJOB}-now-{_stamp()}"
    run = await kubectl("create", "job", job, f"--from=cronjob/{CRONJOB}", confirmed=True)
    if not run.ok:
        return {"ok": False, "reason": "the first backup did not start", "output_tail": tail(run)}
    await kubectl("label", "job", job, f"app.kubernetes.io/part-of={PART_OF}", "--overwrite", confirmed=True)
    wait = await kubectl("wait", "--for=condition=complete", f"job/{job}", "--timeout=300s", timeout=330)
    logs = await kubectl("logs", f"job/{job}", "--all-containers", "--tail=20", timeout=60)
    return {
        "ok": wait.ok,
        "cronjob": CRONJOB,
        "first_run": job,
        "dumps": f"PersistentVolumeClaim {PVC} in namespace {ns}",
        "offsite": uses_offsite,
        "output_tail": tail(logs if logs.ok else wait),
    }


def _stamp() -> str:
    import time

    return time.strftime("%m%d%H%M%S", time.gmtime())
